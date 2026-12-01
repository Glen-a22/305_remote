"""底盘 CAN 报文编解码。

协议来源（实测 + 交叉比对，详见 docs/车端设计文档.md 附录 A）：
  下发 0x001: 01 01 | speed_mmps(i16 LE) | steer_cdeg(i16 LE) | 00 00
             刹车 01 04 | level | 00 00 00 00 00   (可选，需底盘支持)
  上行 0x010: 02 02 | speed_mmps(i16 LE) | steer_cdeg(i16 LE) | battery | flags

符号约定：角度左正右负，速度前正后负。
交叉验证：
  - lc/305/src/vehicle/orin_interface/orin_cmd/src/orin_cmd_node.cpp
  - ros2_ws/src/legend_chassis_adapter_can/src/can_protocol.cpp
  - gzx/testpys/send.py, recive.py（实测样例 01 01 D0 07 B8 0B 00 00 = 2 m/s, 30°）
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Optional

CAN_ID_TX = 0x001
CAN_ID_RX_DEFAULT = 0x010

MARK_DOWN = 0x01
MARK_UP = 0x02

SUB_MOTION = 0x01
SUB_BRAKE = 0x04
SUB_STATUS = 0x02

SPEED_SCALE = 1000.0   # m/s  -> mm/s
ANGLE_SCALE = 100.0    # deg  -> 0.01deg

INT16_MIN, INT16_MAX = -32768, 32767

# flags 字节中的急停位（bit3=0x08；实测 bit7=0x80 是刹车状态，不是急停）
ESTOP_BIT = 3

# 协议层限幅：底盘机械极限的"绝对上限"，业务限幅在 safety 层另做
PROTOCOL_MAX_SPEED_MPS = 2.0
PROTOCOL_MAX_STEER_DEG = 32.0


def _to_i16(value: float) -> int:
    v = int(round(value))
    return max(INT16_MIN, min(INT16_MAX, v))


@dataclass
class ChassisStatus:
    speed_mps: float
    steer_rad: float
    battery: int
    flags: int
    estop: bool
    can_id: int

    @property
    def steer_deg(self) -> float:
        return self.steer_rad * 180.0 / 3.141592653589793


def encode_motion(speed_mps: float, steer_deg: float) -> bytes:
    """运动帧：01 01 + 速度 + 转角 + 0000。"""
    speed = max(-PROTOCOL_MAX_SPEED_MPS, min(PROTOCOL_MAX_SPEED_MPS, float(speed_mps)))
    steer = max(-PROTOCOL_MAX_STEER_DEG, min(PROTOCOL_MAX_STEER_DEG, float(steer_deg)))
    payload = struct.pack("<hh", _to_i16(speed * SPEED_SCALE), _to_i16(steer * ANGLE_SCALE))
    return bytes([MARK_DOWN, SUB_MOTION]) + payload + b"\x00\x00"


def encode_brake(level: int) -> bytes:
    """刹车帧：01 04 + level。level 1..5，0xFF 为全制动。"""
    if level >= 0xFF:
        lvl = 0xFF
    elif level <= 0:
        lvl = 0          # 释放刹车，必须允许 0
    else:
        lvl = max(1, min(5, int(level)))
    return bytes([MARK_DOWN, SUB_BRAKE, lvl, 0, 0, 0, 0, 0])


def decode_status(can_id: int, data: bytes, estop_inverted: bool) -> Optional[ChassisStatus]:
    """解析 0x010 状态帧；不符合协议返回 None（不抛异常）。"""
    if len(data) < 8:
        return None
    if data[0] != MARK_UP or data[1] != SUB_STATUS:
        return None

    raw_speed, raw_angle = struct.unpack_from("<hh", data, 2)
    battery = data[6]
    flags = data[7]
    bit = (flags >> ESTOP_BIT) & 0x01
    # estop_inverted=True 表示 bit=1 为"正常"，bit=0 为急停（本车实测 0x08 常值）
    estop = bool(bit) if not estop_inverted else (bit == 0)

    return ChassisStatus(
        speed_mps=raw_speed / SPEED_SCALE,
        steer_rad=(raw_angle / ANGLE_SCALE) * 3.141592653589793 / 180.0,
        battery=battery,
        flags=flags,
        estop=estop,
        can_id=can_id,
    )


def looks_like_status(data: bytes) -> bool:
    return len(data) >= 2 and data[0] == MARK_UP and data[1] == SUB_STATUS


def describe_frame(can_id: int, data: bytes) -> str:
    return "id=0x%03X data=%s" % (can_id, " ".join("%02X" % b for b in data))
