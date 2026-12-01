#!/usr/bin/env python3
"""rd_cli_client.py —— 最小可用操作端（协议参考实现 / Windows 客户端的对照物）。

用途：
  1. 联调：验证车端 UDP 7000/7001、状态机、看门狗；
  2. 冒烟：不接方向盘也能把"接管-行驶-退出"流程跑通；
  3. 作为 Windows 客户端实现协议时的字节级参照。

安全默认值：**不 arm、不发运动指令**。必须显式 --arm 才会进入 REMOTE。
建议先在 sim 后端或 vcan 上跑，确认无误再对实车操作。

示例：
  # 1) 只收遥测（最安全）
  python3 tools/rd_cli_client.py --host 127.0.0.1

  # 2) 探针测 RTT
  python3 tools/rd_cli_client.py --host 127.0.0.1 --probe

  # 3) 台架接管（sim 后端）：前进 0.5 m/s，10 秒
  python3 tools/rd_cli_client.py --host 127.0.0.1 --arm --speed 0.5 --duration 10
"""

from __future__ import annotations

import argparse
import os
import random
import socket
import struct
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "rd_remote"))
from rd_remote import protocol  # noqa: E402

D2R = 3.141592653589793 / 180.0


class Client:
    def __init__(self, args) -> None:
        self.args = args
        self.key = protocol.parse_key(args.key)
        self.session = args.session
        # 车端要求 seq 严格单调；进程重启后必须换一个大随机起点，
        # 否则会被车端当成重复包全部丢弃（表现为"能收遥测、控制无效"）。
        self.seq = random.randint(1_000_000, 9_000_000)
        self.frame_seq = random.randint(1_000_000, 9_000_000)
        self.tel_seq = -1
        self.rtt_ms = 0.0
        self.loss = 0
        self.recv_count = 0
        self.send_count = 0
        self.last_tel = None
        self.last_tel_wall = 0.0

        # 收发共用一个 socket 且绑定遥测端口：
        # 车端把遥测发到 peer_ip:telemetry_port，探针应答也回源端口，
        # 因此客户端必须在该端口上收，否则 RTT 与遥测都收不到。
        # 按目标地址族选协议：支持 IPv4(ZeroTier) 与 IPv6(双热点直连)
        fam = socket.AF_INET6 if ":" in args.host else socket.AF_INET
        bind = args.bind if args.bind else ("::" if fam == socket.AF_INET6 else "0.0.0.0")
        self.sock = socket.socket(fam, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
        self.sock.bind((bind, args.telemetry_port))
        self.sock.setblocking(False)
        self.get_logger = None  # 无 ROS 依赖的脚本

    # ---------- 发送 ----------
    def send_control(self, speed_mps: float, steer_deg: float, flags: int, mode: int) -> None:
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        self.frame_seq = (self.frame_seq + 1) & 0xFFFFFFFF
        frame = protocol.CmdFrame(
            frame_seq=self.frame_seq,
            t_ms=int(time.monotonic() * 1000) & 0xFFFFFFFF,
            steer_cdeg=int(round(steer_deg * 100)),
            speed_mmps=int(round(speed_mps * 1000)),
            flags=flags,
            mode=mode,
        )
        pkt = protocol.pack_control(self.session, self.seq, [frame], self.key)
        self.sock.sendto(pkt, (self.args.host, self.args.control_port))
        self.send_count += 1

    def send_probe(self) -> None:
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        pkt = protocol.pack_probe(self.session, self.seq, self.seq,
                                  int(time.monotonic() * 1000) & 0xFFFFFFFF, self.key)
        self.sock.sendto(pkt, (self.args.host, self.args.control_port))

    # ---------- 接收 ----------
    def poll(self) -> None:
        while True:
            try:
                data, _ = self.sock.recvfrom(2048)
            except BlockingIOError:
                return
            except OSError:
                return
            try:
                if data[:2] != protocol.MAGIC:
                    continue
                mtype = data[3]
                if mtype == protocol.TYPE_TELEMETRY:
                    session, seq, rec = protocol.unpack_telemetry(data, self.key)
                    if self.tel_seq >= 0 and seq > self.tel_seq + 1:
                        self.loss += seq - self.tel_seq - 1
                    self.tel_seq = seq
                    self.last_tel = rec
                    self.last_tel_wall = time.monotonic()
                    self.recv_count += 1
                elif mtype == protocol.TYPE_PROBE_ACK:
                    _s, _q, _pseq, t1, _t2 = protocol.unpack_probe_ack(data, self.key)
                    now = int(time.monotonic() * 1000) & 0xFFFFFFFF
                    delta = (now - t1) & 0xFFFFFFFF
                    self.rtt_ms = 0.7 * self.rtt_ms + 0.3 * delta
            except protocol.ProtocolError:
                continue
            except Exception:  # noqa: BLE001
                continue

    def hud(self, state_flags: int) -> str:
        rec = self.last_tel
        if rec is None:
            return "[WAIT] 尚未收到遥测"
        age = time.monotonic() - self.last_tel_wall
        st = protocol.STATE_NAMES.get(rec.state, "?")
        return ("[%s] v=%+.2f m/s steer=%+.1f° batt=%d%% can_age=%dms fps=%d "
                "rtt=%.0fms loss=%d%% tel_age=%.0fms flags=%s" % (
                    st, rec.speed_mmps / 1000.0, rec.steer_cdeg / 100.0, rec.battery,
                    rec.can_age_ms, rec.fps, self.rtt_ms,
                    self.loss * 100 // max(1, self.loss + self.recv_count),
                    age * 1000, protocol.fault_text(rec.fault_bits)))


def main() -> int:
    ap = argparse.ArgumentParser(description="远程驾驶最小操作端（协议参考实现）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--bind", default="", help="留空则按目标地址族自动选择")
    ap.add_argument("--control-port", type=int, default=7000)
    ap.add_argument("--telemetry-port", type=int, default=7001)
    ap.add_argument("--session", type=int, default=1)
    ap.add_argument("--key", default="rd-dev-key-change-me")
    ap.add_argument("--arm", action="store_true", help="显式接管（默认只收遥测）")
    ap.add_argument("--speed", type=float, default=0.0, help="目标速度 m/s")
    ap.add_argument("--steer", type=float, default=0.0, help="目标转角 deg，左正右负")
    ap.add_argument("--duration", type=float, default=0.0, help="运行秒数，0=直到 Ctrl-C")
    ap.add_argument("--rate", type=float, default=50.0)
    ap.add_argument("--probe", action="store_true", help="发探针测 RTT")
    ap.add_argument("--no-deadman", action="store_true", help="不按死守键（验证看门狗用）")
    args = ap.parse_args()

    c = Client(args)
    period = 1.0 / max(1.0, args.rate)
    t0 = time.monotonic()
    next_tx = t0
    next_probe = t0
    next_hud = t0

    flags = protocol.F_DEADMAN
    phase = "idle"
    if args.arm:
        phase = "arm"
        flags |= protocol.F_ARM_REQ
    if args.no_deadman:
        flags &= ~protocol.F_DEADMAN

    print("目标 %s:%d session=%d arm=%s speed=%.2f steer=%.1f"
          % (args.host, args.control_port, args.session, args.arm, args.speed, args.steer))

    try:
        while True:
            now = time.monotonic()
            if args.duration and (now - t0) > args.duration:
                break

            if now >= next_tx:
                next_tx += period
                speed = 0.0
                steer = 0.0
                mode = 1
                if phase == "arm" and args.arm:
                    if now - t0 > 1.0:          # 先 arm 1s，再给运动指令
                        phase = "drive"
                    speed, steer = 0.0, 0.0
                if phase == "drive":
                    speed, steer = args.speed, args.steer
                if args.no_deadman:
                    flags &= ~protocol.F_DEADMAN
                c.send_control(speed, steer, flags, mode)

            if args.probe and now >= next_probe:
                next_probe += 0.1
                c.send_probe()

            c.poll()

            if now >= next_hud:
                next_hud += 0.5
                print(c.hud(flags), flush=True)

            time.sleep(0.005)
    except KeyboardInterrupt:
        print("\n中断")

    # 退出前先 disarm + 零速，避免车保持最后指令
    try:
        for _ in range(20):
            c.send_control(0.0, 0.0, protocol.F_DEADMAN | protocol.F_DISARM_REQ, 0)
            time.sleep(0.02)
    finally:
        print("已发送 disarm + 零速，退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
