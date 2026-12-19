"""UDP 链路：绑定 7001（遥测/探针应答），向 7000 发控制与探针。

为什么必须绑定 7001：车端把遥测发到 `对端IP:7001`，探针应答回到来源端口。
控制、遥测、探针共用一个 socket，才能保证"有控制也有遥测"。
"""

from __future__ import annotations

import asyncio
import ctypes
import os
import socket
import time
from collections import deque
from typing import Optional

from .config import Config
from . import protocol as P
from .model import RingBuffer


class VehicleLink(asyncio.DatagramProtocol):
    def __init__(self, cfg: Config, key: bytes):
        self.cfg = cfg
        self.key = key
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.transport: Optional[asyncio.DatagramTransport] = None
        self.bind_error: str = ""

        self.telemetry: Optional[P.Telemetry] = None
        self.telemetry_at: float = 0.0
        self.telemetry_seq: Optional[int] = None
        self.telemetry_gaps: int = 0
        self.telemetry_count: int = 0

        self.rx_packets: int = 0
        self.rx_bytes: int = 0
        self.tx_packets: int = 0
        self.tx_bytes: int = 0
        self.tx_errors: int = 0
        self.auth_fail: int = 0
        self.malformed: int = 0
        self.last_peer: str = ""
        self.last_rx_at: float = 0.0

        self.rtt_ms: float = 0.0
        self.rtt_last: float = 0.0
        self.probe_seq: int = 0
        self.probes_sent: int = 0
        self.probes_acked: int = 0
        self.probe_lost: int = 0
        self._pending_probes: dict[int, float] = {}
        self.rtt_history: RingBuffer = RingBuffer(60)
        self._last_probe_at: float = 0.0
        self.probe_sent_times: deque[float] = deque(maxlen=500)
        self.probe_ack_times: deque[float] = deque(maxlen=500)
        self.redundancy = max(1, int(cfg.control.redundancy))
        self.redundancy_gap_ms = max(0, int(cfg.control.redundancy_gap_ms))
        self.tx_copies = 0

    # ---- 生命周期 ----
    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        try:
            await self.loop.create_datagram_endpoint(
                lambda: self,
                local_addr=("0.0.0.0", self.cfg.vehicle.telemetry_port),
                family=socket.AF_INET,
                allow_broadcast=False,
            )
        except OSError as e:
            self.bind_error = f"绑定 UDP {self.cfg.vehicle.telemetry_port} 失败: {e}"
            raise
        if self.transport:
            sock = self.transport.get_extra_info("socket")
            if sock is not None:
                self._tune_socket(sock)

    @staticmethod
    def _tune_socket(sock) -> None:
        for opt, size in ((socket.SO_RCVBUF, 1 << 20), (socket.SO_SNDBUF, 1 << 20)):
            try:
                sock.setsockopt(socket.SOL_SOCKET, opt, size)
            except OSError:
                pass
        # Windows: 对端重启时 ICMP port-unreachable 会让 UDP socket 收到 WSAECONNRESET，
        # 之后 asyncio 可能再也收不到包（实测：车端重启后客户端永久失联）。
        # 关掉这个行为，UDP 才能像文档预期那样"无连接、可自愈"。
        if os.name == "nt":
            try:
                from ctypes import wintypes
                SIO_UDP_CONNRESET = 0x9800000C
                wsa = ctypes.WinDLL("ws2_32", use_last_error=True)
                inbuf = ctypes.c_int(0)  # BOOL FALSE
                returned = wintypes.DWORD(0)
                rc = wsa.WSAIoctl(ctypes.c_void_p(sock.fileno()),
                                  ctypes.c_ulong(SIO_UDP_CONNRESET),
                                  ctypes.byref(inbuf), ctypes.c_ulong(ctypes.sizeof(inbuf)),
                                  None, 0, ctypes.byref(returned), None, None)
                if rc != 0:
                    ctypes.get_last_error()
            except Exception:
                pass

    async def restart(self) -> None:
        """重建接收套接字（对端重启/本机 ICMP 报错后的自愈手段）。"""
        self.close()
        await asyncio.sleep(0.05)
        await self.start()

    def close(self) -> None:
        if self.transport:
            self.transport.close()
            self.transport = None

    # ---- asyncio 协议回调 ----
    def connection_made(self, transport) -> None:  # type: ignore[override]
        self.transport = transport  # type: ignore[assignment]

    def error_received(self, exc: Exception) -> None:  # type: ignore[override]
        # Windows 上 ICMP 不可达会走到这里，只计数不抛
        self.tx_errors += 1

    def connection_lost(self, exc: Optional[Exception]) -> None:  # type: ignore[override]
        if exc:
            self.bind_error = f"UDP 链路断开: {exc}"
        self.transport = None

    def datagram_received(self, data: bytes, addr) -> None:  # type: ignore[override]
        now = time.monotonic()
        self.rx_packets += 1
        self.rx_bytes += len(data)
        self.last_rx_at = now
        self.last_peer = f"{addr[0]}:{addr[1]}"
        try:
            hdr = P.parse_header(data)
        except P.ProtocolError:
            self.malformed += 1
            return
        try:
            if hdr.msg_type == P.TYPE_TELEMETRY:
                tel = P.parse_telemetry(data, self.key, self.cfg.vehicle.session_id)
                self._on_telemetry(tel, now)
            elif hdr.msg_type == P.TYPE_PROBE_ACK:
                ack = P.parse_probe_ack(data, self.key, self.cfg.vehicle.session_id)
                self._on_probe_ack(ack, now)
            else:
                # 车端不应向操作端发控制/探针
                self.malformed += 1
        except P.ProtocolError:
            self.auth_fail += 1

    # ---- 处理 ----
    def _on_telemetry(self, tel: P.Telemetry, now: float) -> None:
        if self.telemetry_seq is not None:
            gap = P.wrap_delta_u32(tel.seq, self.telemetry_seq)
            if gap == 0:
                return  # 重复包
            if gap > 1:
                self.telemetry_gaps += gap - 1
        self.telemetry_seq = tel.seq
        self.telemetry = tel
        self.telemetry_at = now
        self.telemetry_count += 1

    def _on_probe_ack(self, ack: P.ProbeAck, now: float) -> None:
        sent_at = self._pending_probes.pop(ack.probe_seq, None)
        if sent_at is None:
            return
        sample = (now - sent_at) * 1000.0
        self.probes_acked += 1
        self.probe_ack_times.append(now)
        self.rtt_last = sample
        self.rtt_ms = sample if self.rtt_ms <= 0 else 0.7 * self.rtt_ms + 0.3 * sample
        self.rtt_history.push(sample)

    # ---- 发送 ----
    def send(self, packet: bytes, port: int) -> bool:
        if not self.transport:
            self.tx_errors += 1
            return False
        try:
            self.transport.sendto(packet, (self.cfg.vehicle.host, port))
            self.tx_packets += 1
            self.tx_bytes += len(packet)
            return True
        except OSError:
            self.tx_errors += 1
            return False

    def send_control(self, packet: bytes) -> bool:
        ok = self.send(packet, self.cfg.vehicle.control_port)
        if not ok:
            return False
        # 弱网冗余：同一 seq 错开发送，车端 ctrl_gw 按 seq 去重；副本不计入 tx_hz
        copies = self.redundancy - 1
        if copies <= 0:
            return True
        gap = self.redundancy_gap_ms / 1000.0
        loop = self.loop
        if loop is not None:
            for i in range(1, copies + 1):
                try:
                    loop.call_later(gap * i, self._send_control_copy, packet)
                except RuntimeError:
                    break
        else:
            for _ in range(copies):
                self._send_control_copy(packet)
        return True

    def _send_control_copy(self, packet: bytes) -> None:
        if self.send(packet, self.cfg.vehicle.control_port):
            self.tx_copies += 1

    def send_probe(self, seq: int, t1_ms: int) -> bool:
        pkt = P.build_probe(self.key, self.cfg.vehicle.session_id, seq,
                            self.probe_seq, t1_ms)
        ok = self.send(pkt, self.cfg.vehicle.control_port)
        if ok:
            now = time.monotonic()
            self.probes_sent += 1
            self.probe_sent_times.append(now)
            self._pending_probes[self.probe_seq] = now
            if len(self._pending_probes) > 200:
                oldest = sorted(self._pending_probes.items(), key=lambda kv: kv[1])[:100]
                for k, _ in oldest:
                    self._pending_probes.pop(k, None)
            self.probe_seq = (self.probe_seq + 1) & 0xFFFFFFFF
        return ok

    # ---- 统计 ----
    def telemetry_age_ms(self, now: Optional[float] = None) -> float:
        if not self.telemetry_at:
            return float("inf")
        return ((now or time.monotonic()) - self.telemetry_at) * 1000.0

    @property
    def telemetry_ok(self) -> bool:
        return self.telemetry_at > 0

    def probe_window(self, seconds: float = 5.0) -> dict:
        now = time.monotonic()
        cutoff = now - seconds
        sent = sum(1 for t in self.probe_sent_times if t >= cutoff)
        acked = sum(1 for t in self.probe_ack_times if t >= cutoff)
        if sent > 0:
            loss = int(max(0, min(1000, round((sent - acked) * 1000.0 / sent))))
        else:
            loss = 0
        return {"sent": sent, "acked": acked, "loss_permille": loss}

    def rtt_percentiles(self) -> dict:
        vals = sorted(float(v) for v in self.rtt_history.items)
        if not vals:
            return {"p50": 0.0, "p95": 0.0, "p99": 0.0}

        def pick(p: float) -> float:
            idx = min(len(vals) - 1, max(0, int(round((len(vals) - 1) * p))))
            return vals[idx]

        return {"p50": round(pick(0.50), 1),
                "p95": round(pick(0.95), 1),
                "p99": round(pick(0.99), 1)}

    def as_dict(self) -> dict:
        age = self.telemetry_age_ms()
        tel = self.telemetry
        rtt_pct = self.rtt_percentiles()
        return {
            "peer": self.last_peer,
            "rx": self.rx_packets,
            "tx": self.tx_packets,
            "tx_copies": self.tx_copies,
            "tx_errors": self.tx_errors,
            "auth_fail": self.auth_fail,
            "malformed": self.malformed,
            "bind_error": self.bind_error,
            "age_ms": None if age == float("inf") else round(age, 1),
            "rtt_ms": round(self.rtt_ms, 1),
            "rtt_last_ms": round(self.rtt_last, 1),
            "rtt_p50_ms": rtt_pct["p50"],
            "rtt_p95_ms": rtt_pct["p95"],
            "rtt_p99_ms": rtt_pct["p99"],
            "probes_sent": self.probes_sent,
            "probes_acked": self.probes_acked,
            "probe_loss_permille": (
                round((self.probes_sent - self.probes_acked) * 1000 / self.probes_sent)
                if self.probes_sent else 0),
            "probe_win": self.probe_window(),
            "telemetry_gaps": self.telemetry_gaps,
            "telemetry_count": self.telemetry_count,
            "vehicle": None if tel is None else {
                "state": tel.state,
                "state_name": tel.state_name,
                "speed_mmps": tel.speed_mmps,
                "steer_cdeg": tel.steer_cdeg,
                "battery": tel.battery,
                "fault_bits": tel.fault_bits,
                "faults": tel.faults,
                "can_age_ms": tel.can_age_ms,
                "loss_permille": tel.loss_permille,
                "fps": tel.fps,
                "cpu_pct": tel.cpu_pct,
                "seq": tel.seq,
            },
        }
