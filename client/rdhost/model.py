"""共享数据类型：本地阶段、输入快照、告警、统计。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Phase(str, Enum):
    """操作端本地阶段（车端状态的镜像 + 本地请求态）。"""

    MONITOR = "MONITOR"       # 只发心跳，零速
    ARMING = "ARMING"         # 已发 ARM_REQ，等车端进入 REMOTE
    DRIVING = "DRIVING"       # 车端已 REMOTE，指令生效
    DISARMING = "DISARMING"   # 已发 DISARM_REQ，等车端回 IDLE
    ESTOPPED = "ESTOPPED"     # 本地急停锁存，需人工解除


class InputSource(str, Enum):
    NONE = "none"
    GAMEPAD = "gamepad"
    KEYBOARD = "keyboard"


class Gear(str, Enum):
    """挡位：空挡不使能动力，前进/后退才允许油门。"""

    NEUTRAL = "neutral"
    FORWARD = "forward"
    REVERSE = "reverse"

    @property
    def label(self) -> str:
        return {"neutral": "空挡", "forward": "前进", "reverse": "后退"}[self.value]

    @classmethod
    def parse(cls, value: str) -> "Gear":
        v = str(value).lower()
        for g in cls:
            if v in (g.value, g.label):
                return g
        raise ValueError(f"未知挡位: {value}")


@dataclass(slots=True)
class PadState:
    """手柄线程发布的最新原始状态。"""

    connected: bool = False
    name: str = ""
    guid: str = ""
    axes: tuple[float, ...] = ()
    buttons: tuple[int, ...] = ()
    hat: tuple[int, int] = (0, 0)
    updated_at: float = 0.0
    poll_age_ms: float = 0.0
    error: str = ""


@dataclass(slots=True)
class InputSnapshot:
    """控制环消费的归一化输入。"""

    source: InputSource = InputSource.NONE
    gear: Gear = Gear.NEUTRAL
    gear_label: str = "空挡"   # 排挡杆学习后的具体挡位，如 "3挡"
    deadman: bool = False       # 兼容车端 DEADMAN 位：挡位 != 空挡 时为 True
    steer_norm: float = 0.0      # -1..1，左正右负
    throttle: float = 0.0        # 0..1
    brake: float = 0.0           # 0..1
    reverse: bool = False
    wheel_deg: float = 0.0       # 方向盘角（±wheel_range_deg）
    speed_mps: float = 0.0       # 期望速度（不含方向）
    gamepad_connected: bool = False
    calibrated: bool = False
    deadman_reason: str = ""     # 用于 UI 解释"为什么没死守"


@dataclass
class Warning:
    level: str  # info | warn | error
    text: str
    code: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"level": self.level, "text": self.text, "code": self.code}


@dataclass
class RingBuffer:
    """定长环形缓冲：日志与统计。"""

    capacity: int = 200
    items: list[Any] = field(default_factory=list)

    def push(self, item: Any) -> None:
        self.items.append(item)
        if len(self.items) > self.capacity:
            del self.items[: len(self.items) - self.capacity]

    def last(self, n: int) -> list[Any]:
        return self.items[-n:]


def now_s() -> float:
    return time.monotonic()
