"""G29 排挡杆映射与学习向导。

排挡杆在 SDL 里是一组按键（H 型各挡一个按钮）。学习一次后存
``config/shifter.json``，之后挡杆位置直接决定 空挡 / 前进(N挡) / 后退(R挡)。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from .model import Gear, PadState

STEP_LABELS = ["前进", "倒挡", "空挡"]
MIN_SAMPLES = 3
# G29 方向盘按键是 0-11，排挡杆按键从 12 开始；前进挡（1-6）都落在这个区间。
SHIFTER_MIN_BUTTON = 12


@dataclass
class ShifterMap:
    forward: dict[int, str] = field(default_factory=dict)   # button -> "1挡"...
    reverse: dict[int, str] = field(default_factory=dict)   # button -> "倒挡"
    created_at: str = ""

    def valid(self) -> bool:
        return bool(self.forward or self.reverse)

    def gear_for(self, pressed: Iterable[int]) -> tuple[Gear, str]:
        p = set(pressed)
        for btn, label in self.reverse.items():
            if btn in p:
                return Gear.REVERSE, label
        for btn, label in self.forward.items():
            if btn in p:
                return Gear.FORWARD, label
        # 只学习了 1 挡也能用：排挡杆区间内任意前进挡按键（2-6 挡）都算前进，
        # 避免挂 2 挡时被判成空挡导致车辆突然零速（看起来像“急停”）。
        if any(b >= SHIFTER_MIN_BUTTON for b in p):
            return Gear.FORWARD, "前进"
        return Gear.NEUTRAL, "空挡"

    def to_dict(self) -> dict:
        return {
            "created_at": self.created_at,
            "forward": {str(k): v for k, v in self.forward.items()},
            "reverse": {str(k): v for k, v in self.reverse.items()},
        }

    @classmethod
    def from_dict(cls, d: dict) -> "ShifterMap":
        return cls(
            forward={int(k): str(v) for k, v in (d.get("forward") or {}).items()},
            reverse={int(k): str(v) for k, v in (d.get("reverse") or {}).items()},
            created_at=str(d.get("created_at", "")),
        )

    @classmethod
    def load(cls, path: Path) -> Optional["ShifterMap"]:
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        m = cls.from_dict(d)
        return m if m.valid() else None

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.created_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
                        encoding="utf-8")


class ShifterWizard:
    def __init__(self, path: Path):
        self.path = path
        self.active = False
        self.step_index = 0
        self.buttons: dict[str, int] = {}
        self.message = ""
        self.error = ""
        self.samples: list[tuple[int, ...]] = []
        self._pressed_now: tuple[int, ...] = ()

    def start(self) -> None:
        self.active = True
        self.step_index = 0
        self.buttons.clear()
        self.samples.clear()
        self.message = ""
        self.error = ""

    def cancel(self) -> None:
        self.active = False
        self.message = "已取消"

    def tick(self, pad: PadState) -> None:
        if not self.active or not pad.connected:
            return
        self._pressed_now = tuple(i for i, v in enumerate(pad.buttons) if v)
        self.samples.append(self._pressed_now)
        if len(self.samples) > 40:
            del self.samples[0]

    def advance(self) -> bool:
        """记录当前挡位对应的按键；最后一步后保存并返回 True。"""
        if not self.active:
            return False
        pressed = set(self._pressed_now)
        label = STEP_LABELS[self.step_index]
        if label == "空挡":
            if pressed:
                self.error = "空挡不应有按键：请把挡杆挂回空挡（松开）后重试"
                return False
            self.error = ""
            self.step_index += 1
            self.samples.clear()
            return self._finish()
        if not pressed:
            self.error = f"没有检测到按键：请把挡杆挂到「{label}」并保持住"
            return False
        used = set(self.buttons.values())
        cand = [b for b in sorted(pressed) if b not in used]
        if not cand:
            self.error = "这个按键已经被前面的挡位占用了，请换挡后重试"
            return False
        self.buttons[label] = cand[0]
        self.error = ""
        self.step_index += 1
        self.samples.clear()
        if self.step_index >= len(STEP_LABELS):
            return self._finish()
        return False

    def _finish(self) -> bool:
        fwd = {b: label for label, b in self.buttons.items() if label == "前进"}
        rev = {b: label for label, b in self.buttons.items() if label == "倒挡"}
        m = ShifterMap(forward=fwd, reverse=rev)
        if not m.forward or not m.reverse:
            self.error = "缺少前进挡或倒挡，学习未完成"
            return False
        m.save(self.path)
        self.active = False
        self.message = "排挡杆学习完成，已保存"
        return True

    def as_dict(self) -> dict:
        return {
            "active": self.active,
            "step": self.step_index,
            "total": len(STEP_LABELS),
            "title": STEP_LABELS[self.step_index] if self.active else "",
            "pressed": list(self._pressed_now),
            "mapped": {label: b for label, b in self.buttons.items()},
            "message": self.message,
            "error": self.error,
        }
