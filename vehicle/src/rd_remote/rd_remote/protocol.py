"""远程驾驶 UDP 线协议（控制 / 遥测 / 探针）。

本模块是车端与操作端的唯一协议来源，Windows 客户端应按本文件的
字节布局实现。所有多字节整数均为小端。

报文总览
--------
控制  操作端 -> 车端  UDP 7000  : 20B 头 + 2x16B 帧 = 52B @ 50Hz
遥测  车端 -> 操作端  UDP 7001  : 20B 头 + 20B 记录 = 40B @ 20Hz
探针  操作端 -> 车端  UDP 7000  : 20B 头 + 8B  (seq,t1)
应答  车端 -> 操作端  UDP 7001  : 20B 头 + 8B  (seq,t1) 回显

头部 20B: magic(2) ver(1) type(1) session(4) seq(4) hmac(8)
"""

from __future__ import annotations

import hashlib
import hmac
import struct
from dataclasses import dataclass
from typing import List, Optional

MAGIC = b"RD"
VERSION = 1

TYPE_CONTROL = 1
TYPE_TELEMETRY = 2
TYPE_PROBE = 3
TYPE_PROBE_ACK = 4

HEADER = struct.Struct("<2sBBII8s")      # 20 B
FRAME = struct.Struct("<IIhhHBB")        # 16 B
TELEMETRY = struct.Struct("<IhhBBHHHHBB")  # 20 B
PROBE = struct.Struct("<II")             # 8 B

HEADER_LEN = HEADER.size          # 20
FRAME_LEN = FRAME.size            # 16
CONTROL_LEN = HEADER_LEN + 2 * FRAME_LEN   # 52
TELEMETRY_LEN = HEADER_LEN + TELEMETRY.size  # 40
PROBE_LEN = HEADER_LEN + PROBE.size        # 28

HMAC_TAG_LEN = 8

# ---- flags 位定义（与设计文档 5.4.3 一致）----
F_DEADMAN = 1 << 0
F_ESTOP_REQ = 1 << 1
F_BRAKE = 1 << 2
F_REVERSE = 1 << 3
F_LIGHTS = 1 << 4
F_ARM_REQ = 1 << 5
F_DISARM_REQ = 1 << 6
F_TAKEOVER = 1 << 7

FLAG_NAMES = {
    F_DEADMAN: "deadman",
    F_ESTOP_REQ: "estop_req",
    F_BRAKE: "brake",
    F_REVERSE: "reverse",
    F_LIGHTS: "lights",
    F_ARM_REQ: "arm_req",
    F_DISARM_REQ: "disarm_req",
    F_TAKEOVER: "takeover",
}

# ---- 状态机取值（与 RdStatus.state 一致）----
ST_IDLE = 0
ST_ARMED = 1
ST_REMOTE = 2
ST_STOPPING = 3
ST_FAULT = 4
ST_AUTO = 5

STATE_NAMES = {
    ST_IDLE: "IDLE",
    ST_ARMED: "ARMED",
    ST_REMOTE: "REMOTE",
    ST_STOPPING: "STOPPING",
    ST_FAULT: "FAULT",
    ST_AUTO: "AUTO",
}

# ---- 故障位（与设计文档 6.7 一致）----
FAULT_CAN_TIMEOUT = 1 << 0
FAULT_ESTOP_HW = 1 << 1
FAULT_ESTOP_SW = 1 << 2
FAULT_VIDEO_LOST = 1 << 3
FAULT_CTRL_LOST = 1 << 4
FAULT_CHASSIS = 1 << 5
FAULT_OVERSPEED = 1 << 6
FAULT_LOW_BATTERY = 1 << 7
FAULT_CAM_MISMATCH = 1 << 8
FAULT_CLOCK_SKEW = 1 << 9
FAULT_AUTONOMY_CONFLICT = 1 << 10
FAULT_THERMAL = 1 << 11
FAULT_STORAGE_FULL = 1 << 12
FAULT_NET_DEGRADED = 1 << 13
FAULT_SESSION_CONFLICT = 1 << 14
FAULT_INTERNAL = 1 << 15

FAULT_NAMES = {
    FAULT_CAN_TIMEOUT: "CAN_TIMEOUT",
    FAULT_ESTOP_HW: "ESTOP_HW",
    FAULT_ESTOP_SW: "ESTOP_SW",
    FAULT_VIDEO_LOST: "VIDEO_LOST",
    FAULT_CTRL_LOST: "CTRL_LOST",
    FAULT_CHASSIS: "CHASSIS_FAULT",
    FAULT_OVERSPEED: "OVERSPEED",
    FAULT_LOW_BATTERY: "LOW_BATTERY",
    FAULT_CAM_MISMATCH: "CAM_MISMATCH",
    FAULT_CLOCK_SKEW: "CLOCK_SKEW",
    FAULT_AUTONOMY_CONFLICT: "AUTONOMY_CONFLICT",
    FAULT_THERMAL: "THERMAL",
    FAULT_STORAGE_FULL: "STORAGE_FULL",
    FAULT_NET_DEGRADED: "NET_DEGRADED",
    FAULT_SESSION_CONFLICT: "SESSION_CONFLICT",
    FAULT_INTERNAL: "INTERNAL",
}


class ProtocolError(Exception):
    """报文非法。调用方应静默丢弃并计数，不要抛到事件循环外。"""


def fault_text(bits: int) -> str:
    names = [n for b, n in FAULT_NAMES.items() if bits & b]
    return ",".join(names) if names else "OK"


def flag_text(flags: int) -> str:
    names = [n for b, n in FLAG_NAMES.items() if flags & b]
    return ",".join(names) if names else "-"


def _tag(key: bytes, header_without_tag: bytes, payload: bytes) -> bytes:
    """HMAC-SHA256 截断 8 字节，覆盖头部前 12 字节 + 载荷。"""
    return hmac.new(key, header_without_tag + payload, hashlib.sha256).digest()[:HMAC_TAG_LEN]


def _build_header(session: int, seq: int, mtype: int, payload: bytes, key: bytes) -> bytes:
    head12 = struct.pack("<2sBBII", MAGIC, VERSION, mtype, session, seq)
    return head12 + _tag(key, head12, payload)


def _parse_header(buf: bytes, key: bytes, expect_type: int):
    if len(buf) < HEADER_LEN:
        raise ProtocolError("short_header")
    magic, ver, mtype, session, seq, tag = HEADER.unpack_from(buf, 0)
    if magic != MAGIC:
        raise ProtocolError("bad_magic")
    if ver != VERSION:
        raise ProtocolError("bad_version")
    if mtype != expect_type:
        raise ProtocolError("bad_type")
    payload = buf[HEADER_LEN:]
    want = _tag(key, buf[:12], payload)
    if not hmac.compare_digest(tag, want):
        raise ProtocolError("bad_hmac")
    return session, seq, payload


@dataclass
class CmdFrame:
    frame_seq: int
    t_ms: int
    steer_cdeg: int
    speed_mmps: int
    flags: int
    mode: int


@dataclass
class TelRecord:
    t_ms: int
    speed_mmps: int
    steer_cdeg: int
    battery: int
    state: int
    fault_bits: int
    can_age_ms: int
    rtt_ms: int
    loss_permille: int
    fps: int
    cpu_pct: int
    loss_win_permille: int = 0


def pack_control(session: int, seq: int, frames: List[CmdFrame], key: bytes) -> bytes:
    """frames: 新帧在前，最多 2 帧；不足 2 帧则重复最后一帧。"""
    if not frames:
        raise ValueError("frames 不能为空")
    if len(frames) == 1:
        frames = [frames[0], frames[0]]
    body = b"".join(
        FRAME.pack(f.frame_seq, f.t_ms, f.steer_cdeg, f.speed_mmps, f.flags, f.mode, 0)
        for f in frames[:2]
    )
    return _build_header(session, seq, TYPE_CONTROL, body, key) + body


def unpack_control(buf: bytes, key: bytes):
    session, seq, payload = _parse_header(buf, key, TYPE_CONTROL)
    if len(payload) != 2 * FRAME_LEN:
        raise ProtocolError("bad_len")
    frames = []
    for i in range(2):
        fs, t_ms, steer, speed, flags, mode, rsvd = FRAME.unpack_from(payload, i * FRAME_LEN)
        frames.append(CmdFrame(fs, t_ms, steer, speed, flags, mode))
    # 取 frame_seq 最大者（新的在前，但容忍乱序）
    best = max(frames, key=lambda f: f.frame_seq)
    return session, seq, best


def pack_telemetry(session: int, seq: int, rec: TelRecord, key: bytes) -> bytes:
    body = TELEMETRY.pack(
        rec.t_ms, rec.speed_mmps, rec.steer_cdeg, rec.battery, rec.state,
        rec.fault_bits, rec.can_age_ms, rec.rtt_ms, rec.loss_permille,
        rec.fps, rec.cpu_pct,
    )
    # 可选扩展字段：5 秒窗口控制丢包（千分比）。旧客户端只读前 20B，仍然兼容。
    body += struct.pack("<H", max(0, min(1000, int(rec.loss_win_permille))))
    return _build_header(session, seq, TYPE_TELEMETRY, body, key) + body


def unpack_telemetry(buf: bytes, key: bytes):
    session, seq, payload = _parse_header(buf, key, TYPE_TELEMETRY)
    if len(payload) not in (TELEMETRY.size, TELEMETRY.size + 2):
        raise ProtocolError("bad_len")
    vals = TELEMETRY.unpack_from(payload, 0)
    loss_win = struct.unpack_from("<H", payload, TELEMETRY.size)[0] if len(payload) >= TELEMETRY.size + 2 else 0
    return session, seq, TelRecord(*vals, loss_win_permille=loss_win)


def pack_probe(session: int, seq: int, probe_seq: int, t1_ms: int, key: bytes) -> bytes:
    body = PROBE.pack(probe_seq, t1_ms)
    return _build_header(session, seq, TYPE_PROBE, body, key) + body


def unpack_probe(buf: bytes, key: bytes):
    session, seq, payload = _parse_header(buf, key, TYPE_PROBE)
    if len(payload) != PROBE.size:
        raise ProtocolError("bad_len")
    pseq, t1 = PROBE.unpack(payload)
    return session, seq, pseq, t1


def pack_probe_ack(session: int, seq: int, probe_seq: int, t1_ms: int,
                   t2_ms: int, key: bytes) -> bytes:
    """应答回显 t1，并追加车端处理时刻 t2，便于分离链路与处理耗时。"""
    body = PROBE.pack(probe_seq, t1_ms) + struct.pack("<I", t2_ms)
    return _build_header(session, seq, TYPE_PROBE_ACK, body, key) + body


def unpack_probe_ack(buf: bytes, key: bytes):
    session, seq, payload = _parse_header(buf, key, TYPE_PROBE_ACK)
    if len(payload) < PROBE.size:
        raise ProtocolError("bad_len")
    pseq, t1 = PROBE.unpack_from(payload, 0)
    t2 = struct.unpack_from("<I", payload, PROBE.size)[0] if len(payload) >= 12 else 0
    return session, seq, pseq, t1, t2


def is_control_packet(buf: bytes) -> bool:
    return len(buf) == CONTROL_LEN and buf[:2] == MAGIC


def parse_key(text: str) -> bytes:
    """接受 64 位十六进制字符串；也接受 ASCII 口令（短于 64 字符时直接取字节）。"""
    text = (text or "").strip()
    if not text:
        raise ValueError("session_key 不能为空")
    try:
        raw = bytes.fromhex(text)
        if raw:
            return raw
    except ValueError:
        pass
    return text.encode("utf-8")
