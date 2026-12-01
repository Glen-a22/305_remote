#!/usr/bin/env python3
"""本地假车端：在 Windows 上模拟 Jetson 车端的 UDP 协议与状态机，便于无真车联调。

刻意与车端实现保持同一套"安全语义"：
* 只认 HMAC/会话号正确、seq 单调递增的控制包；
* IDLE --ARM_REQ+DEADMAN 持续 500ms--> ARMED --> REMOTE；
* DEADMAN 松开 / 控制断链 500ms / DISARM_REQ → STOPPING（2 m/s² 减速）→ IDLE；
* ESTOP_REQ / 底盘超时 → FAULT（锁存，需复位）；
* 150pps 限流、双帧取最大 frame_seq。

视频默认用 MJPEG（OpenCV 编码，浏览器 createImageBitmap 解码），仅用于联调；
真车是 H.264/AVCC + WebCodecs，同一套 16B 帧头与 hello 握手。

用法::

    python tools/mock_vehicle.py --video            # 127.0.0.1:7000/7001/8443
    python tools/mock_vehicle.py --auto-reset-fault-after 5
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hmac
import json
import math
import socket
import struct
import sys
import time
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rdhost import protocol as P  # noqa: E402

try:
    import cv2  # type: ignore
    import numpy as np  # type: ignore
except Exception:  # pragma: no cover
    cv2 = None
    np = None


STATE_NAMES = P.STATE_NAMES


class MockVehicle(asyncio.DatagramProtocol):
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.key = P.parse_key(args.session_key)
        self.session_id = args.session_id
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.transport: Optional[asyncio.DatagramTransport] = None

        self.state = P.STATE_IDLE
        self.speed_mmps = 0
        self.steer_cdeg = 0
        self.battery = 87
        self.fault_bits = 0
        self.can_age_ms = 18
        self.video_fps = 30 if (args.video or getattr(args, "video_fixture", None)) else 0
        self.cpu = 38
        self.arm_since = 0.0
        self.fault_since = 0.0
        self.last_ctrl_at = 0.0
        self.last_ctrl_seq: Optional[int] = None
        self.last_frame_seq: Optional[int] = None
        self.peer: Optional[tuple[str, int]] = None
        self.ctrl_count = 0
        self.auth_fail = 0
        self.seq_drop = 0
        self.rate_drop = 0
        self._rate_window: list[float] = []
        self._telem_seq = 0
        self._last_telem_sent_at = 0.0
        self._loss_permille = 0
        self._recv_since_report = 0
        self._tx_bytes = 0
        self.cmd = {"steer": 0, "speed": 0, "flags": 0, "mode": 0}
        self.video_clients = 0
        self._stop = False

    # ---------- asyncio ----------
    def connection_made(self, transport) -> None:  # type: ignore[override]
        self.transport = transport  # type: ignore[assignment]
        sock = transport.get_extra_info("socket")
        if sock is not None:
            for opt, size in ((socket.SO_RCVBUF, 1 << 20), (socket.SO_SNDBUF, 1 << 20)):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, opt, size)
                except OSError:
                    pass

    # ---------- 收包 ----------
    def datagram_received(self, data: bytes, addr) -> None:  # type: ignore[override]
        now = time.monotonic()
        self.peer = (addr[0], addr[1])
        try:
            hdr = P.parse_header(data)
        except P.ProtocolError:
            return
        self._rate_window.append(now)
        cutoff = now - 1.0
        while self._rate_window and self._rate_window[0] < cutoff:
            self._rate_window.pop(0)
        if len(self._rate_window) > self.args.max_pps:
            self.rate_drop += 1
            return
        try:
            if hdr.msg_type == P.TYPE_CONTROL:
                pkt = P.parse_control(data, self.key, self.session_id)
                self._on_control(pkt, now)
            elif hdr.msg_type == P.TYPE_PROBE:
                probe_seq, t1 = P.parse_probe(data, self.key, self.session_id)
                self._on_probe(probe_seq, t1, addr)
            else:
                self.auth_fail += 1
        except P.ProtocolError:
            self.auth_fail += 1

    def _on_control(self, pkt: P.ControlPacket, now: float) -> None:
        if self.last_ctrl_seq is not None:
            delta = P.wrap_delta_u32(pkt.seq, self.last_ctrl_seq)
            if delta == 0:
                return
            if delta > 0x7FFFFFFF:
                # 序号回退（客户端重启）：真车会丢弃；假车端为便于联调自动重新同步
                self.seq_drop += 1
                self._log("客户端 seq 回退，已重新同步（真车会持续丢弃，请确认客户端用随机大数起步）")
                self.last_ctrl_seq = None
                self._loss_permille = 0
                return
            if delta > 1:
                self._loss_permille = min(1000, int((delta - 1) * 40))
        self.last_ctrl_seq = pkt.seq
        self.last_ctrl_at = now
        self.ctrl_count += 1
        frame = pkt.newest
        if self.last_frame_seq is not None and frame.frame_seq == self.last_frame_seq:
            return
        self.last_frame_seq = frame.frame_seq
        self.cmd = {"steer": frame.steer_cdeg, "speed": frame.speed_mmps,
                    "flags": frame.flags, "mode": frame.mode}
        self._apply_command(frame, now)

    def _on_probe(self, probe_seq: int, t1: int, addr) -> None:
        if not self.transport:
            return
        head = struct.pack("<2sBBII", P.MAGIC, P.VERSION, P.TYPE_PROBE_ACK,
                           self.session_id, (self._telem_seq + 1) & 0xFFFFFFFF)
        payload = struct.pack("<III", probe_seq, t1, P.mono_ms())
        tag = hmac.new(self.key, head + payload, "sha256").digest()[:8]
        self.transport.sendto(head + tag + payload, addr)

    # ---------- 状态机 ----------
    def _apply_command(self, f: P.Frame, now: float) -> None:
        flags = f.flags
        deadman = bool(flags & P.FLAG_DEADMAN)
        if flags & P.FLAG_ESTOP_REQ:
            self._fault(0x0004, "操作端软急停")  # bit2 = ESTOP_SW
            return
        if self.state == P.STATE_FAULT:
            return
        if self.state == P.STATE_IDLE:
            if (flags & P.FLAG_ARM_REQ) and deadman and abs(self.speed_mmps) < 50:
                self.state = P.STATE_ARMED
                self.arm_since = now
                self._log("IDLE → ARMED：收到接管请求")
            return
        if self.state == P.STATE_ARMED:
            if not deadman:
                self.state = P.STATE_IDLE
                self._log("ARMED → IDLE：死守键松开")
                return
            if now - self.arm_since >= 0.5:
                self.state = P.STATE_REMOTE
                self._log("ARMED → REMOTE：死守保持 500ms，接管生效")
            return
        if self.state == P.STATE_REMOTE:
            if flags & P.FLAG_DISARM_REQ:
                self.state = P.STATE_STOPPING
                self._log("REMOTE → STOPPING：主动退出")
                return
            if not deadman:
                self.state = P.STATE_STOPPING
                self._log("REMOTE → STOPPING：死守键松开")
                return
            if f.mode != 1:
                self.state = P.STATE_STOPPING
                self._log("REMOTE → STOPPING：mode != 1")
                return
            if now - self.last_ctrl_at > 0.5:
                self.state = P.STATE_STOPPING
                self.fault_bits |= 1 << 4  # CTRL_LOST
                self._log("REMOTE → STOPPING：控制断链 500ms")
                return
            self._target_from_cmd(f)
            return
        if self.state == P.STATE_STOPPING:
            self.cmd["speed"] = 0
            self.cmd["steer"] = 0
            if flags & P.FLAG_ESTOP_REQ:
                self._fault(0x0004, "操作端软急停")

    def _target_from_cmd(self, f: P.Frame) -> None:
        max_speed = self.args.max_speed_mmps
        steer = max(-self.args.max_steer_cdeg, min(self.args.max_steer_cdeg, f.steer_cdeg))
        speed = f.speed_mmps
        if f.flags & P.FLAG_BRAKE:
            speed = 0
        if speed < 0 and not (f.flags & P.FLAG_REVERSE):
            speed = 0
        if f.flags & P.FLAG_REVERSE:
            speed = max(-self.args.max_reverse_mmps, min(0, speed))
        else:
            speed = max(0, min(max_speed, speed))
        self.cmd["steer"] = steer
        self.cmd["speed"] = speed

    def _fault(self, bits: int, why: str) -> None:
        if self.state == P.STATE_FAULT:
            return
        self.state = P.STATE_FAULT
        self.fault_bits |= bits
        self.fault_since = time.monotonic()
        self._log(f"→ FAULT：{why}（fault=0x{self.fault_bits:04x}），需复位")

    def _reset(self, why: str) -> None:
        if self.state != P.STATE_FAULT:
            return
        self.state = P.STATE_IDLE
        self.fault_bits = 0
        self.speed_mmps = 0
        self._log(f"FAULT → IDLE：{why}")

    # ---------- 底盘积分 ----------
    async def chassis_loop(self) -> None:
        dt = 0.02
        while not self._stop:
            now = time.monotonic()
            # 控制断链看门狗
            if self.state in (P.STATE_ARMED, P.STATE_REMOTE) and now - self.last_ctrl_at > 0.5:
                self.state = P.STATE_STOPPING
                self.fault_bits |= 1 << 4
                self._log("→ STOPPING：控制断链 500ms（CTRL_LOST）")
            if self.state == P.STATE_STOPPING:
                self.cmd["speed"] = 0
                self.cmd["steer"] = 0
            # 速度趋近（加速 1.5 m/s²，减速 2.0 m/s²）
            target = self.cmd["speed"]
            diff = target - self.speed_mmps
            limit = 2.0 if abs(target) < abs(self.speed_mmps) else 1.5
            step = limit * 1000 * dt
            if abs(diff) <= step:
                self.speed_mmps = target
            else:
                self.speed_mmps += int(math.copysign(step, diff))
            # 转角趋近（300°/s）
            st = self.cmd["steer"]
            sd = st - self.steer_cdeg
            sstep = 300 * 100 * dt
            if abs(sd) <= sstep:
                self.steer_cdeg = st
            else:
                self.steer_cdeg += int(math.copysign(sstep, sd))
            if self.state == P.STATE_STOPPING and abs(self.speed_mmps) < 20:
                self.speed_mmps = 0
                self.steer_cdeg = 0
                no_deadman = not (self.cmd["flags"] & P.FLAG_DEADMAN)
                if no_deadman or self.last_ctrl_at == 0 or time.monotonic() - self.last_ctrl_at > 0.3:
                    self.state = P.STATE_IDLE
                    self._log("STOPPING → IDLE：已停稳")
            if self.state == P.STATE_FAULT and self.args.auto_reset_fault_after > 0:
                if time.monotonic() - self.fault_since > self.args.auto_reset_fault_after:
                    self._reset(f"假车端自动复位（{self.args.auto_reset_fault_after}s）")
            self.can_age_ms = 18 + int((math.sin(now * 3) + 1) * 4)
            await asyncio.sleep(dt)

    async def telemetry_loop(self) -> None:
        period = 0.05
        while not self._stop:
            if self.peer and self.transport:
                self._telem_seq = (self._telem_seq + 1) & 0xFFFFFFFF
                head = struct.pack("<2sBBII", P.MAGIC, P.VERSION, P.TYPE_TELEMETRY,
                                   self.session_id, self._telem_seq)
                record = struct.pack(
                    "<IhhBBHHHHBB", P.mono_ms(), self.speed_mmps, self.steer_cdeg,
                    self.battery, self.state, self.fault_bits, self.can_age_ms, 0,
                    self._loss_permille, self.video_fps if self.args.video else 0, self.cpu)
                tag = hmac.new(self.key, head + record, "sha256").digest()[:8]
                try:
                    self.transport.sendto(head + tag + record,
                                          (self.peer[0], self.args.telemetry_port))
                    self._last_telem_sent_at = time.monotonic()
                except OSError:
                    pass
            await asyncio.sleep(period)

    async def stats_loop(self) -> None:
        while not self._stop:
            await asyncio.sleep(10)
            self._log(f"控制通道 ok={self.ctrl_count} auth_fail={self.auth_fail} "
                      f"seq_drop={self.seq_drop} rate_drop={self.rate_drop} "
                      f"peer={self.peer} state={STATE_NAMES.get(self.state)} "
                      f"v={self.speed_mmps}mm/s")

    # ---------- 视频 ----------
    def _load_fixture(self) -> Optional[dict]:
        """加载 H.264/AVCC 夹具（tests/fixtures/*.json，由 Edge VideoEncoder 生成）。"""
        if not self.args.video_fixture:
            return None
        raw = json.loads(Path(self.args.video_fixture).read_text(encoding="utf-8"))
        frames = [(f["type"], base64.b64decode(f["data"])) for f in raw["frames"]]
        if not frames:
            raise ValueError("夹具没有帧")
        return {"codec": raw["codec"], "width": raw["width"], "height": raw["height"],
                "fps": raw.get("fps", 30), "avcc": raw.get("avcc") or "", "frames": frames}

    def _video_frame(self, t: float) -> bytes:
        assert cv2 is not None and np is not None
        w, h = 960, 540
        img = np.zeros((h, w, 3), dtype=np.uint8)
        img[:, :] = (18, 22, 28)
        grid = 60
        for x in range(0, w, grid):
            cv2.line(img, (x, 0), (x, h), (40, 46, 54), 1)
        for y in range(0, h, grid):
            cv2.line(img, (0, y), (w, y), (40, 46, 54), 1)
        # 扫描线 + 目标
        cx = int(w / 2 + math.sin(t * 0.7) * w * 0.22)
        cy = int(h / 2 + math.cos(t * 0.9) * h * 0.18)
        cv2.circle(img, (cx, cy), 46, (60, 200, 255), 2)
        cv2.line(img, (cx - 70, cy), (cx + 70, cy), (60, 200, 255), 1)
        cv2.line(img, (cx, cy - 70), (cx, cy + 70), (60, 200, 255), 1)
        cv2.putText(img, "MOCK CAMERA 960x540", (24, 40), cv2.FONT_HERSHEY_SIMPLEX,
                    0.8, (180, 190, 200), 2)
        cv2.putText(img, f"{t:10.2f}s", (24, h - 24), cv2.FONT_HERSHEY_SIMPLEX,
                    0.7, (120, 220, 160), 2)
        cv2.putText(img, f"state={STATE_NAMES.get(self.state)} v={self.speed_mmps/1000:+.2f}m/s",
                    (24, 76), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (200, 200, 120), 1)
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 72])
        return buf.tobytes() if ok else b""

    async def video_server(self) -> None:
        from aiohttp import web
        fixture = self._load_fixture()
        if fixture is None and not self.args.video:
            return
        if fixture is None and cv2 is None:
            print("[mock] 未安装 opencv，视频已禁用", file=sys.stderr)
            return
        fps = fixture["fps"] if fixture else 20

        async def ws_handler(request: web.Request) -> web.WebSocketResponse:
            ws = web.WebSocketResponse(heartbeat=10.0)
            await ws.prepare(request)
            self.video_clients += 1
            if fixture:
                hello = {"type": "hello", "codec": fixture["codec"],
                         "width": fixture["width"], "height": fixture["height"],
                         "fps": fps, "avcc": fixture["avcc"], "header": "VBIQ",
                         "mock": True, "source": "fixture"}
            else:
                hello = {"type": "hello", "codec": "mjpeg", "width": 960, "height": 540,
                         "fps": fps, "header": "VBIQ", "mock": True}
            await ws.send_str(json.dumps(hello))
            seq = 0
            idx = 0
            want_idr = asyncio.Event()
            try:
                async def reader():
                    async for msg in ws:
                        if msg.type == 1 and '"idr"' in msg.data:
                            want_idr.set()
                rtask = asyncio.create_task(reader())
                while not ws.closed and not self._stop:
                    seq = (seq + 1) & 0xFFFFFFFF
                    if fixture:
                        if want_idr.is_set():
                            want_idr.clear()
                            idx = 0  # 夹具首帧是关键帧
                        kind, payload = fixture["frames"][idx % len(fixture["frames"])]
                        idx += 1
                        key = kind == "key"
                    else:
                        payload = self._video_frame(time.monotonic())
                        key = True  # MJPEG 每帧独立可解
                    if payload:
                        head = struct.pack("<BBBB IQ", 0x56, 1, 1 if key else 0, 0, seq,
                                           int(time.monotonic() * 1e9) & 0xFFFFFFFFFFFFFFFF)
                        await ws.send_bytes(head + payload)
                    await asyncio.sleep(1 / fps)
                rtask.cancel()
            except (ConnectionResetError, asyncio.CancelledError):
                pass
            finally:
                self.video_clients -= 1
            return ws

        app = web.Application()
        app.router.add_get("/", ws_handler)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self.args.video_host, self.args.video_port)
        await site.start()
        source = f"H.264/AVCC 夹具 {fixture['codec']}" if fixture else "MJPEG 联调"
        self._log(f"视频 WS 已启动 ws://{self.args.video_host}:{self.args.video_port}（{source}）")
        try:
            while not self._stop:
                await asyncio.sleep(1)
        finally:
            await runner.cleanup()

    # ---------- 工具 ----------
    def _log(self, text: str) -> None:
        print(f"[mock {time.strftime('%H:%M:%S')}] {text}", flush=True)


async def main_async(args: argparse.Namespace) -> None:
    veh = MockVehicle(args)
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: veh, local_addr=(args.host, args.ctrl_port), family=socket.AF_INET)
    veh.loop = loop
    print(f"[mock] 控制/遥测 {args.host}:{args.ctrl_port}  会话 {args.session_id}  "
          f"限速 {args.max_speed_mmps/1000:.2f} m/s")
    print(f"[mock] 重要：这是假车端，仅供联调；真车行为以 Jetson 为准")
    tasks = [asyncio.create_task(veh.chassis_loop()),
             asyncio.create_task(veh.telemetry_loop()),
             asyncio.create_task(veh.stats_loop())]
    if args.video or args.video_fixture:
        tasks.append(asyncio.create_task(veh.video_server()))
    try:
        await asyncio.gather(*tasks)
    except asyncio.CancelledError:
        pass
    finally:
        veh._stop = True
        transport.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="本地假车端（UDP 控制/遥测 + 可选 MJPEG 视频）")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--ctrl-port", type=int, default=7000)
    p.add_argument("--telemetry-port", type=int, default=7001,
                   help="遥测回发到客户端该端口（与客户端 telemetry_port 一致）")
    p.add_argument("--session-id", type=int, default=1)
    p.add_argument("--session-key", default="rd-dev-key-change-me")
    p.add_argument("--max-speed-mmps", type=int, default=1000)
    p.add_argument("--max-reverse-mmps", type=int, default=400)
    p.add_argument("--max-steer-cdeg", type=int, default=3000)
    p.add_argument("--max-pps", type=int, default=150)
    p.add_argument("--auto-reset-fault-after", type=float, default=0.0,
                   help="FAULT 后自动复位秒数（0=不复位，贴近真车）")
    p.add_argument("--video", action="store_true", default=False, help="启用 MJPEG 视频 WS")
    p.add_argument("--video-fixture", default=None,
                   help="回放 H.264/AVCC 夹具（tests/fixtures/*.json），用于验证 WebCodecs 解码路径")
    p.add_argument("--video-host", default="127.0.0.1")
    p.add_argument("--video-port", type=int, default=8443)
    return p


def main() -> int:
    args = build_parser().parse_args()
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        print("\n[mock] 已停止")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
