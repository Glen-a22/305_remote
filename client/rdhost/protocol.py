"""远程驾驶 UDP 线协议（操作端实现，与车端 `rd_remote/protocol.py` 逐字节兼容）。

报文结构::

    [20B 头][载荷]
    magic 'RD' | version 1 | type u8 | session_id u32 LE | seq u32 LE | hmac8
    hmac8 = HMAC-SHA256(key, head[0:12] || payload)[0:8]

四种类型：
    1 控制 52B = 头 + 2×16B 帧（新帧在前，旧帧在后，"双帧冗余"）
    2 遥测 40B = 头 + 20B 记录（车端可再追加 2B：5 秒窗口控制丢包，旧客户端忽略）
    3 探针 28B = 头 + probe_seq u32 + t1_ms u32
    4 应答 32B = 头 + probe_seq u32 + t1_ms u32 + t2_ms u32

设计文档第 12 节的三组测试向量是 `selftest()` 的固定断言，任何改动都必须保持它们通过。
"""

from __future__ import annotations

import hashlib
import hmac
import struct
import time
from dataclasses import dataclass
from typing import Optional

MAGIC = b"RD"
VERSION = 1

TYPE_CONTROL = 1
TYPE_TELEMETRY = 2
TYPE_PROBE = 3
TYPE_PROBE_ACK = 4

HEADER_SIZE = 20
CONTROL_FRAME_SIZE = 16
CONTROL_PAYLOAD_SIZE = 32
CONTROL_PACKET_SIZE = 52
TELEMETRY_RECORD_SIZE = 20
TELEMETRY_PACKET_SIZE = 40
PROBE_PAYLOAD_SIZE = 8
PROBE_PACKET_SIZE = 28
PROBE_ACK_PAYLOAD_SIZE = 12
PROBE_ACK_PACKET_SIZE = 32

# ---- 控制帧 flags（设计文档 5.3） -------------------------------------------
FLAG_DEADMAN = 1 << 0
FLAG_ESTOP_REQ = 1 << 1
FLAG_BRAKE = 1 << 2
FLAG_REVERSE = 1 << 3
FLAG_LIGHTS = 1 << 4
FLAG_ARM_REQ = 1 << 5
FLAG_DISARM_REQ = 1 << 6
FLAG_TAKEOVER = 1 << 7

FLAG_NAMES = {
    FLAG_DEADMAN: "DEADMAN",
    FLAG_ESTOP_REQ: "ESTOP_REQ",
    FLAG_BRAKE: "BRAKE",
    FLAG_REVERSE: "REVERSE",
    FLAG_LIGHTS: "LIGHTS",
    FLAG_ARM_REQ: "ARM_REQ",
    FLAG_DISARM_REQ: "DISARM_REQ",
    FLAG_TAKEOVER: "TAKEOVER",
}

# ---- 车端状态（设计文档 8.1） -----------------------------------------------
STATE_IDLE = 0
STATE_ARMED = 1
STATE_REMOTE = 2
STATE_STOPPING = 3
STATE_FAULT = 4
STATE_AUTO = 5

STATE_NAMES = {
    STATE_IDLE: "IDLE",
    STATE_ARMED: "ARMED",
    STATE_REMOTE: "REMOTE",
    STATE_STOPPING: "STOPPING",
    STATE_FAULT: "FAULT",
    STATE_AUTO: "AUTO",
}

# ---- 故障位（设计文档第 9 节） ----------------------------------------------
FAULT_NAMES = {
    0: "CAN_TIMEOUT",
    1: "ESTOP_HW",
    2: "ESTOP_SW",
    3: "VIDEO_LOST",
    4: "CTRL_LOST",
    5: "CHASSIS_FAULT",
    6: "OVERSPEED",
    7: "LOW_BATTERY",
    8: "CAM_MISMATCH",
    9: "CLOCK_SKEW",
    10: "AUTONOMY_CONFLICT",
    11: "THERMAL",
    12: "STORAGE_FULL",
    13: "NET_DEGRADED",
    14: "SESSION_CONFLICT",
    15: "INTERNAL",
}
#: 必须人工在车端复位的锁存故障
LATCHED_FAULTS = {0, 1, 2, 5, 8, 10, 15}

FAULT_TEXT = {
    "CAN_TIMEOUT": "底盘失联",
    "ESTOP_HW": "底盘急停",
    "ESTOP_SW": "操作端软急停",
    "VIDEO_LOST": "视频中断",
    "CTRL_LOST": "控制断链",
    "CHASSIS_FAULT": "底盘故障",
    "OVERSPEED": "超速",
    "LOW_BATTERY": "电量低",
    "CAM_MISMATCH": "相机不符",
    "CLOCK_SKEW": "时钟偏差",
    "AUTONOMY_CONFLICT": "多写者冲突",
    "THERMAL": "过温",
    "STORAGE_FULL": "磁盘满",
    "NET_DEGRADED": "链路降级",
    "SESSION_CONFLICT": "会话冲突",
    "INTERNAL": "车端内部异常",
}


class ProtocolError(ValueError):
    """报文不合法（头部、类型、长度、HMAC、会话号）。"""


# ---- 时间与键 ---------------------------------------------------------------

def mono_ms() -> int:
    """单调毫秒（32 位回绕由调用方按差值处理）。"""
    return int(time.monotonic() * 1000) & 0xFFFFFFFF


def wrap_delta_u32(newer: int, older: int) -> int:
    """32 位无符号回绕差值：newer - older。"""
    return (newer - older) & 0xFFFFFFFF


def parse_key(text: str) -> bytes:
    """会话密钥：64 位十六进制串按 hex 解码，否则按 UTF-8 取字节（与车端一致）。"""
    s = (text or "").strip()
    if not s:
        raise ProtocolError("session_key 不能为空")
    if len(s) == 64:
        try:
            return bytes.fromhex(s)
        except ValueError:
            pass
    return s.encode("utf-8")


def flags_text(flags: int) -> str:
    return "|".join(name for bit, name in FLAG_NAMES.items() if flags & bit) or "0"


def fault_names(bits: int) -> list[str]:
    return [name for bit, name in FAULT_NAMES.items() if bits & (1 << bit)]


def fault_texts(bits: int) -> list[str]:
    return [FAULT_TEXT[name] for name in fault_names(bits)]


# ---- 控制帧 -----------------------------------------------------------------

@dataclass(slots=True)
class Frame:
    """16 字节控制帧（设计文档 5.2）。"""

    frame_seq: int
    t_ms: int
    steer_cdeg: int = 0
    speed_mmps: int = 0
    flags: int = 0
    mode: int = 0

    def pack(self) -> bytes:
        return struct.pack(
            "<IIhhHBB",
            self.frame_seq & 0xFFFFFFFF,
            self.t_ms & 0xFFFFFFFF,
            _clamp_i16(self.steer_cdeg),
            _clamp_i16(self.speed_mmps),
            self.flags & 0xFFFF,
            self.mode & 0xFF,
            0,
        )

    @classmethod
    def unpack(cls, buf: bytes) -> "Frame":
        if len(buf) < CONTROL_FRAME_SIZE:
            raise ProtocolError(f"控制帧长度不足: {len(buf)}")
        fseq, t_ms, steer, speed, flags, mode, _rsvd = struct.unpack_from("<IIhhHBB", buf, 0)
        return cls(fseq, t_ms, steer, speed, flags, mode)


@dataclass(slots=True)
class ControlPacket:
    session_id: int
    seq: int
    frames: tuple[Frame, ...]

    @property
    def newest(self) -> Frame:
        return max(self.frames, key=lambda f: f.frame_seq)


@dataclass(slots=True)
class Telemetry:
    """20 字节遥测记录（设计文档 6.2）。"""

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
    seq: int = 0
    # 可选扩展：车端在 20B 后追加 2B 的 5 秒窗口控制丢包；旧车端/旧客户端为 None
    loss_win_permille: Optional[int] = None

    @property
    def state_name(self) -> str:
        return STATE_NAMES.get(self.state, f"UNKNOWN({self.state})")

    @property
    def speed_mps(self) -> float:
        return self.speed_mmps / 1000.0

    @property
    def steer_deg(self) -> float:
        return self.steer_cdeg / 100.0

    @property
    def faults(self) -> list[str]:
        return fault_names(self.fault_bits)

    @property
    def fault_texts(self) -> list[str]:
        return fault_texts(self.fault_bits)

    @property
    def latched_fault(self) -> bool:
        return any(bits in LATCHED_FAULTS for bits in range(16) if self.fault_bits & (1 << bits))


def _clamp_i16(v: int) -> int:
    return max(-32768, min(32767, int(v)))


def _head12(msg_type: int, session_id: int, seq: int) -> bytes:
    return struct.pack("<2sBBII", MAGIC, VERSION, msg_type & 0xFF,
                       session_id & 0xFFFFFFFF, seq & 0xFFFFFFFF)


def _sign(key: bytes, head12: bytes, payload: bytes) -> bytes:
    return hmac.new(key, head12 + payload, hashlib.sha256).digest()[:8]


def _seal(key: bytes, msg_type: int, session_id: int, seq: int, payload: bytes) -> bytes:
    head = _head12(msg_type, session_id, seq)
    return head + _sign(key, head, payload) + payload


# ---- 发送端构造 -------------------------------------------------------------

def build_control(key: bytes, session_id: int, seq: int,
                  new_frame: Frame, old_frame: Optional[Frame] = None) -> bytes:
    """控制包 52B：新帧在前、旧帧在后（旧帧缺省时用新帧填充）。"""
    payload = new_frame.pack() + (old_frame or new_frame).pack()
    return _seal(key, TYPE_CONTROL, session_id, seq, payload)


def build_probe(key: bytes, session_id: int, seq: int, probe_seq: int, t1_ms: int) -> bytes:
    payload = struct.pack("<II", probe_seq & 0xFFFFFFFF, t1_ms & 0xFFFFFFFF)
    return _seal(key, TYPE_PROBE, session_id, seq, payload)


# ---- 接收端解析 -------------------------------------------------------------

@dataclass(slots=True)
class Header:
    msg_type: int
    session_id: int
    seq: int
    payload: bytes
    tag: bytes


def parse_header(data: bytes) -> Header:
    """只校验 magic/version/长度，不校验 HMAC（用于统计非法包）。"""
    if len(data) < HEADER_SIZE:
        raise ProtocolError(f"报文过短: {len(data)}")
    magic, version, msg_type, session_id, seq = struct.unpack_from("<2sBBII", data, 0)
    if magic != MAGIC:
        raise ProtocolError(f"magic 错误: {magic!r}")
    if version != VERSION:
        raise ProtocolError(f"版本不支持: {version}")
    if msg_type not in (TYPE_CONTROL, TYPE_TELEMETRY, TYPE_PROBE, TYPE_PROBE_ACK):
        raise ProtocolError(f"未知类型: {msg_type}")
    return Header(msg_type, session_id, seq, data[HEADER_SIZE:], data[12:20])


def _open(data: bytes, key: bytes, expect_type: int,
          session_id: Optional[int] = None) -> Header:
    hdr = parse_header(data)
    if hdr.msg_type != expect_type:
        raise ProtocolError(f"类型不匹配: {hdr.msg_type} != {expect_type}")
    expected_tag = _sign(key, data[:12], hdr.payload)
    if not hmac.compare_digest(hdr.tag, expected_tag):
        raise ProtocolError("HMAC 校验失败（密钥/会话号不一致或实现错误）")
    if session_id is not None and hdr.session_id != session_id:
        raise ProtocolError(f"会话号不匹配: {hdr.session_id} != {session_id}")
    return hdr


def parse_control(data: bytes, key: bytes, session_id: Optional[int] = None) -> ControlPacket:
    hdr = _open(data, key, TYPE_CONTROL, session_id)
    if len(hdr.payload) < CONTROL_PAYLOAD_SIZE:
        raise ProtocolError(f"控制载荷长度不足: {len(hdr.payload)}")
    f0 = Frame.unpack(hdr.payload[0:16])
    f1 = Frame.unpack(hdr.payload[16:32])
    return ControlPacket(hdr.session_id, hdr.seq, (f0, f1))


def parse_telemetry(data: bytes, key: bytes, session_id: Optional[int] = None) -> Telemetry:
    hdr = _open(data, key, TYPE_TELEMETRY, session_id)
    if len(hdr.payload) < TELEMETRY_RECORD_SIZE:
        raise ProtocolError(f"遥测载荷长度不足: {len(hdr.payload)}")
    (t_ms, speed, steer, battery, state, fault_bits, can_age,
     rtt_ms, loss, fps, cpu) = struct.unpack_from("<IhhBBHHHHBB", hdr.payload, 0)
    loss_win = None
    if len(hdr.payload) >= TELEMETRY_RECORD_SIZE + 2:
        loss_win = struct.unpack_from("<H", hdr.payload, TELEMETRY_RECORD_SIZE)[0]
    return Telemetry(t_ms, speed, steer, battery, state, fault_bits, can_age,
                     rtt_ms, loss, fps, cpu, seq=hdr.seq,
                     loss_win_permille=loss_win)


@dataclass(slots=True)
class ProbeAck:
    probe_seq: int
    t1_ms: int
    t2_ms: int
    seq: int = 0


def parse_probe_ack(data: bytes, key: bytes, session_id: Optional[int] = None) -> ProbeAck:
    hdr = _open(data, key, TYPE_PROBE_ACK, session_id)
    if len(hdr.payload) < PROBE_ACK_PAYLOAD_SIZE:
        raise ProtocolError(f"探针应答长度不足: {len(hdr.payload)}")
    probe_seq, t1_ms, t2_ms = struct.unpack_from("<III", hdr.payload, 0)
    return ProbeAck(probe_seq, t1_ms, t2_ms, seq=hdr.seq)


def parse_probe(data: bytes, key: bytes, session_id: Optional[int] = None) -> tuple[int, int]:
    """仅假车端/测试用：解析探针 (probe_seq, t1_ms)。"""
    hdr = _open(data, key, TYPE_PROBE, session_id)
    if len(hdr.payload) < PROBE_PAYLOAD_SIZE:
        raise ProtocolError(f"探针长度不足: {len(hdr.payload)}")
    return struct.unpack_from("<II", hdr.payload, 0)


# ---- 固定测试向量（设计文档第 12 节） ---------------------------------------

_VECTORS = {
    "control": (
        dict(seq=100, frame_seq=42, t_ms=0x186A0, steer_cdeg=-1234,
             speed_mmps=500, flags=FLAG_DEADMAN | FLAG_ARM_REQ, mode=1),
        "52440101010000006400000053fdf4b6287d4cd42a000000a08601002efbf40121000100"
        "2a000000a08601002efbf40121000100",
    ),
    "telemetry": (
        dict(seq=7, t_ms=0x186A0, speed_mmps=500, steer_cdeg=-1234, battery=87,
             state=2, fault_bits=0, can_age_ms=25, rtt_ms=0, loss_permille=3,
             fps=30, cpu_pct=41),
        "52440102010000000700000000b2c5612f2f943ca0860100f4012efb570200001900000003001e29",
    ),
    "probe": (
        dict(seq=5, probe_seq=5, t1_ms=0x186A0),
        "5244010301000000050000007fd7261835520b9605000000a0860100",
    ),
}

# The placeholder is deliberately not a usable credential; deployments must set their own key.
DEFAULT_KEY_TEXT = "CHANGE_ME"
# Fixed vector key used only by the byte-exact protocol regression fixtures.
_VECTOR_KEY_TEXT = "rd-dev-key-change-me"


def selftest(key_text: str = _VECTOR_KEY_TEXT) -> list[tuple[str, bool, str]]:
    """用文档测试向量做逐字节自检，返回 [(名称, 是否通过, 说明)]。"""
    key = parse_key(key_text)
    results: list[tuple[str, bool, str]] = []

    c = _VECTORS["control"][0]
    pkt = build_control(key, 1,
                        c["seq"],
                        Frame(c["frame_seq"], c["t_ms"], c["steer_cdeg"],
                              c["speed_mmps"], c["flags"], c["mode"]))
    ok = pkt.hex() == _VECTORS["control"][1]
    results.append(("控制包 52B (seq=100,fseq=42)", ok, pkt.hex() if not ok else "逐字节一致"))

    t = _VECTORS["telemetry"][0]
    payload = struct.pack("<IhhBBHHHHBB", t["t_ms"], t["speed_mmps"], t["steer_cdeg"],
                          t["battery"], t["state"], t["fault_bits"], t["can_age_ms"],
                          t["rtt_ms"], t["loss_permille"], t["fps"], t["cpu_pct"])
    pkt = _seal(key, TYPE_TELEMETRY, 1, t["seq"], payload)
    ok = pkt.hex() == _VECTORS["telemetry"][1]
    results.append(("遥测包 40B (seq=7)", ok, pkt.hex() if not ok else "逐字节一致"))

    pr = _VECTORS["probe"][0]
    pkt = build_probe(key, 1, pr["seq"], pr["probe_seq"], pr["t1_ms"])
    ok = pkt.hex() == _VECTORS["probe"][1]
    results.append(("探针包 28B (seq=5)", ok, pkt.hex() if not ok else "逐字节一致"))
    return results


def _print_selftest() -> int:
    bad = 0
    for name, ok, detail in selftest():
        print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")
        bad += 0 if ok else 1
    print(f"FAIL={bad}")
    return 1 if bad else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_print_selftest())
