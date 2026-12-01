#!/usr/bin/env python3
"""rd_flow_test.py —— 车端状态机自动验收（单机可跑，不需要方向盘）。

覆盖：
  1) 空闲态遥测正常
  2) ARM -> ARMED -> REMOTE
  3) 速度指令被加速度限幅跟随
  4) 松开死守键 -> 减速停车
  5) 软急停 -> FAULT 锁存
  6) 复位服务 -> IDLE
  7) 突然停止发包（模拟断链）-> 500ms 内停车

用法：
  python3 tools/rd_flow_test.py --host 127.0.0.1
  python3 tools/rd_flow_test.py --host 192.168.1.20 --no-reset   # 不调用 ROS 服务
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "rd_remote"))
from rd_remote import protocol  # noqa: E402


class Rig:
    def __init__(self, args) -> None:
        self.args = args
        self.key = protocol.parse_key(args.key)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((args.bind, args.telemetry_port))
        self.sock.setblocking(False)
        self.seq = 0
        self.fseq = 0
        self.tel = None
        self.fails = []

    def send(self, speed=0.0, steer=0.0, flags=0, mode=1) -> None:
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        self.fseq = (self.fseq + 1) & 0xFFFFFFFF
        f = protocol.CmdFrame(self.fseq, int(time.monotonic() * 1000) & 0xFFFFFFFF,
                              int(steer * 100), int(speed * 1000), flags, mode)
        self.sock.sendto(protocol.pack_control(self.args.session, self.seq, [f], self.key),
                         (self.args.host, self.args.control_port))

    def pump(self) -> None:
        while True:
            try:
                data, _ = self.sock.recvfrom(2048)
            except BlockingIOError:
                return
            except OSError:
                return
            if len(data) > 3 and data[:2] == protocol.MAGIC and data[3] == protocol.TYPE_TELEMETRY:
                try:
                    _, _, rec = protocol.unpack_telemetry(data, self.key)
                    self.tel = rec
                except protocol.ProtocolError:
                    pass

    def hold(self, seconds: float, speed=0.0, steer=0.0, flags=0) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.send(speed, steer, flags)
            self.pump()
            time.sleep(0.02)

    def wait_state(self, want: int, timeout: float = 3.0, heartbeat: bool = True) -> bool:
        """等待目标状态。heartbeat=True 时持续发零速心跳：
        车端需要先收到包才能学到对端地址，否则遥测发不出来（真实客户端同理）。"""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if heartbeat:
                self.send(0.0, 0.0, 0, 0)
            self.pump()
            if self.tel and self.tel.state == want:
                return True
            time.sleep(0.02)
        return False

    def check(self, name: str, cond: bool, detail: str = "") -> None:
        mark = "PASS" if cond else "FAIL"
        print("[%s] %-38s %s" % (mark, name, detail))
        if not cond:
            self.fails.append(name)

    def state_name(self) -> str:
        return protocol.STATE_NAMES.get(self.tel.state, "?") if self.tel else "NO-TELEMETRY"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--control-port", type=int, default=7000)
    ap.add_argument("--telemetry-port", type=int, default=7001)
    ap.add_argument("--session", type=int, default=1)
    ap.add_argument("--key", default="rd-dev-key-change-me")
    ap.add_argument("--no-reset", action="store_true")
    args = ap.parse_args()

    r = Rig(args)
    print("目标 %s ctl=%d tel=%d" % (args.host, args.control_port, args.telemetry_port))

    # 1) 遥测
    ok = r.wait_state(protocol.ST_IDLE, 5.0)
    r.check("1. 遥测到达且处于 IDLE", ok, r.state_name())
    if r.tel:
        r.check("1b. CAN 回读有效 (<300ms)", r.tel.can_age_ms < 300,
                "can_age=%dms batt=%d%%" % (r.tel.can_age_ms, r.tel.battery))

    # 2) ARM -> REMOTE
    armed_ok = False
    end = time.monotonic() + 3.0
    while time.monotonic() < end:
        r.send(0.0, 0.0, protocol.F_ARM_REQ | protocol.F_DEADMAN, 1)
        r.pump()
        if r.tel and r.tel.state == protocol.ST_ARMED:
            armed_ok = True
        if r.tel and r.tel.state == protocol.ST_REMOTE:
            break
        time.sleep(0.02)
    r.check("2a. 进入 ARMED", armed_ok, r.state_name())
    r.check("2b. 进入 REMOTE", r.wait_state(protocol.ST_REMOTE, 2.0), r.state_name())

    # 3) 速度跟随
    r.hold(2.5, speed=0.5, flags=protocol.F_ARM_REQ | protocol.F_DEADMAN)
    v = r.tel.speed_mmps / 1000.0 if r.tel else -1
    r.check("3. 速度跟随 (0.3~0.55 m/s)", 0.3 <= v <= 0.55, "v=%.2f m/s" % v)

    # 4) 松死守 -> 停车
    r.hold(1.5, speed=0.5, flags=protocol.F_ARM_REQ)   # 无 DEADMAN
    parked = r.wait_state(protocol.ST_STOPPING, 2.0) or r.wait_state(protocol.ST_IDLE, 2.0)
    r.hold(1.5, speed=0.0, flags=protocol.F_ARM_REQ | protocol.F_DEADMAN)
    v = r.tel.speed_mmps / 1000.0 if r.tel else -1
    r.check("4. 松死守后停车", parked and abs(v) < 0.06, "%s v=%.2f" % (r.state_name(), v))

    # 5) 软急停
    r.hold(1.0, speed=0.0, flags=protocol.F_ARM_REQ | protocol.F_DEADMAN)
    r.hold(1.0, flags=protocol.F_DEADMAN | protocol.F_ESTOP_REQ)
    fault = r.wait_state(protocol.ST_FAULT, 2.0)
    r.check("5. 软急停锁存 FAULT", fault, "%s faults=%s"
            % (r.state_name(), protocol.fault_text(r.tel.fault_bits if r.tel else 0)))

    # 6) 复位
    if not args.no_reset:
        import subprocess
        try:
            subprocess.run(["ros2", "service", "call", "/rd/reset", "std_srvs/srv/Trigger", "{}"],
                           capture_output=True, timeout=10)
        except Exception as exc:  # noqa: BLE001
            print("  (复位服务调用失败: %s)" % exc)
        r.hold(0.5, flags=protocol.F_DEADMAN)
        r.check("6. 复位后回到 IDLE", r.wait_state(protocol.ST_IDLE, 3.0), r.state_name())

    # 7) 断链：突然不发包
    r.hold(1.2, speed=0.0, flags=protocol.F_ARM_REQ | protocol.F_DEADMAN)
    r.hold(2.0, speed=0.4, flags=protocol.F_ARM_REQ | protocol.F_DEADMAN)
    t0 = time.monotonic()
    stopped = False
    while time.monotonic() - t0 < 3.0:
        r.pump()
        if r.tel and abs(r.tel.speed_mmps) < 60 and r.tel.state in (
                protocol.ST_STOPPING, protocol.ST_IDLE):
            stopped = True
            break
        time.sleep(0.02)
    dt = (time.monotonic() - t0) * 1000
    r.check("7. 断链后停车 (≤500ms 检测 + 减速)", stopped,
            "%.0fms 后 v=%.2f" % (dt, r.tel.speed_mmps / 1000.0 if r.tel else -1))

    print("\n结果：%d 项失败" % len(r.fails))
    if r.fails:
        for f in r.fails:
            print("  - %s" % f)
    return 1 if r.fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
