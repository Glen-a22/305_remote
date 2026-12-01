"""罗技 G29 读取（pygame / SDL2，后台线程）与标定数据模型。

SDL2 在 Windows 上把 G29 暴露成 DirectInput 手柄：4 轴（方向盘 + 油门 + 刹车 + 离合）、
25 键、1 个 hat。轴索引在不同固件/G HUB 版本下可能变化，因此**不写死索引**，
一律由标定向导学习并存到 ``config/g29.json``。
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

# 必须在 import pygame 之前设置：
# - dummy 视频驱动：服务无窗口
# - 允许后台事件：窗口失焦时仍能读到方向盘
os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", "1")
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

from .model import PadState  # noqa: E402

DEFAULT_DEADZONE = 0.02


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


@dataclass(slots=True)
class WheelCal:
    axis: int = 0
    center: float = 0.0
    left: float = -1.0
    right: float = 1.0

    def norm(self, raw: float) -> float:
        """归一化到 -1..1，左正右负。"""
        if raw >= self.center:
            span = self.right - self.center
        else:
            span = self.center - self.left
        if abs(span) < 1e-6:
            return 0.0
        n = (raw - self.center) / span
        return _clamp(-n, -1.0, 1.0)

    def valid(self) -> bool:
        return (abs(self.left - self.center) > 0.25
                and abs(self.right - self.center) > 0.25
                and (self.left - self.center) * (self.right - self.center) < 0)


@dataclass(slots=True)
class PedalCal:
    axis: int = 1
    rest: float = 0.0
    full: float = -1.0

    def norm(self, raw: float) -> float:
        span = self.full - self.rest
        if abs(span) < 1e-6:
            return 0.0
        return _clamp((raw - self.rest) / span, 0.0, 1.0)

    def valid(self) -> bool:
        return abs(self.full - self.rest) > 0.12


@dataclass
class Calibration:
    device: str = ""
    guid: str = ""
    created_at: str = ""
    wheel: WheelCal = field(default_factory=WheelCal)
    throttle: PedalCal = field(default_factory=PedalCal)
    brake: PedalCal = field(default_factory=PedalCal)
    buttons: dict[str, Optional[int]] = field(default_factory=dict)

    # ---- 序列化 ----
    def to_dict(self) -> dict:
        return {
            "device": self.device,
            "guid": self.guid,
            "created_at": self.created_at,
            "wheel": {"axis": self.wheel.axis, "center": self.wheel.center,
                      "left": self.wheel.left, "right": self.wheel.right},
            "throttle": {"axis": self.throttle.axis, "rest": self.throttle.rest,
                         "full": self.throttle.full},
            "brake": {"axis": self.brake.axis, "rest": self.brake.rest,
                      "full": self.brake.full},
            "buttons": dict(self.buttons),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Calibration":
        w = d.get("wheel") or {}
        t = d.get("throttle") or {}
        b = d.get("brake") or {}
        return cls(
            device=d.get("device", ""),
            guid=d.get("guid", ""),
            created_at=d.get("created_at", ""),
            wheel=WheelCal(int(w.get("axis", 0)), float(w.get("center", 0.0)),
                           float(w.get("left", -1.0)), float(w.get("right", 1.0))),
            throttle=PedalCal(int(t.get("axis", 1)), float(t.get("rest", 0.0)),
                              float(t.get("full", -1.0))),
            brake=PedalCal(int(b.get("axis", 2)), float(b.get("rest", 0.0)),
                           float(b.get("full", -1.0))),
            buttons={k: (None if v is None else int(v))
                     for k, v in (d.get("buttons") or {}).items()},
        )

    def validate(self) -> list[str]:
        errs: list[str] = []
        if not self.wheel.valid():
            errs.append("方向盘标定无效（左/中/右三点行程不足或方向异常）")
        if not self.throttle.valid():
            errs.append("油门标定无效（踩下与松开的差值过小）")
        if not self.brake.valid():
            errs.append("刹车标定无效（踩下与松开的差值过小）")
        if self.throttle.axis == self.brake.axis:
            # G29 常见"组合踏板"：油门/刹车共用一根轴、方向相反
            if ((self.throttle.full - self.throttle.rest)
                    * (self.brake.full - self.brake.rest)) >= 0:
                errs.append("组合踏板模式下油门与刹车方向相同，无法区分")
        if self.wheel.axis in (self.throttle.axis, self.brake.axis):
            errs.append("方向盘与踏板轴冲突")
        for name, idx in self.buttons.items():
            if idx is not None and not (0 <= idx < 64):
                errs.append(f"{name} 按键索引非法: {idx}")
        return errs

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
                        encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> tuple[Optional["Calibration"], str]:
        if not path.exists():
            return None, "尚未标定"
        try:
            cal = cls.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError) as e:
            return None, f"标定文件损坏: {e}"
        errs = cal.validate()
        if errs:
            return None, "标定文件无效: " + "; ".join(errs)
        return cal, ""

    @classmethod
    def defaults(cls) -> "Calibration":
        """罗技 G29 内置默认映射（免标定直接用）。

        实测：方向盘 A0（左 -1 / 右 +1），油门 A1、刹车 A2（松开 +1，踩到底 -1），
        A3 为离合。死守键默认取右拨片（button 4），空格同样可用。
        """
        return cls(
            device="G29 (内置默认映射)",
            guid="",
            created_at=datetime.now().isoformat(timespec="seconds"),
            wheel=WheelCal(axis=0, center=0.0, left=-1.0, right=1.0),
            # 实测（2026-11-14）：A0 方向盘、A1 离合、A2 油门、A3 刹车。
            # rest 取 0：松开读 +1 或设备未初始化读 0 都归零，不会静止半油门。
            throttle=PedalCal(axis=2, rest=0.0, full=-1.0),
            brake=PedalCal(axis=3, rest=0.0, full=-1.0),
            buttons={"deadman": 4, "estop": None, "reverse": None},
        )


class GamepadReader:
    """后台线程按 poll_hz 读取手柄，线程安全地发布 PadState。"""

    def __init__(self, poll_hz: float = 100.0, calibration: Optional[Calibration] = None):
        self._interval = 1.0 / max(10.0, poll_hz)
        self._lock = threading.Lock()
        self._state = PadState()
        self._cal: Optional[Calibration] = calibration
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._pygame = None

    # ---- 生命周期 ----
    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, name="g29-reader", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    # ---- 对外 ----
    def snapshot(self) -> PadState:
        with self._lock:
            s = self._state
            return PadState(
                connected=s.connected, name=s.name, guid=s.guid,
                axes=tuple(s.axes), buttons=tuple(s.buttons), hat=tuple(s.hat),
                updated_at=s.updated_at,
                poll_age_ms=(time.monotonic() - s.updated_at) * 1000.0 if s.updated_at else -1.0,
                error=s.error,
            )

    @property
    def calibration(self) -> Optional[Calibration]:
        with self._lock:
            return self._cal

    def set_calibration(self, cal: Optional[Calibration]) -> None:
        with self._lock:
            self._cal = cal

    def _publish(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self._state, k, v)
            self._state.updated_at = time.monotonic()

    # ---- 线程体 ----
    def _run(self) -> None:
        try:
            import pygame  # noqa: F401
        except Exception as e:  # pragma: no cover - 环境缺依赖
            self._publish(connected=False, error=f"pygame 不可用: {e}")
            return
        self._pygame = pygame
        # 必须 pygame.init()：只 joystick.init() 时 pump() 会报 "video system not initialized"，
        # 表现为手柄每 200ms "连接/断开" 抖动。
        pygame.init()
        pygame.joystick.init()
        joy = None
        last_scan = 0.0
        while self._running:
            now = time.monotonic()
            try:
                if joy is None and now - last_scan > 1.0:
                    last_scan = now
                    if pygame.joystick.get_count() > 0:
                        joy = pygame.joystick.Joystick(0)
                        joy.init()
                        self._publish(connected=True, name=joy.get_name(),
                                      guid=joy.get_guid(), error="")
                if joy is not None:
                    pygame.event.pump()
                    if pygame.joystick.get_count() == 0 or not joy.get_init():
                        raise RuntimeError("手柄断开")
                    n_axes = joy.get_numaxes()
                    axes = tuple(round(joy.get_axis(i), 4) for i in range(n_axes))
                    buttons = tuple(joy.get_button(i) for i in range(joy.get_numbuttons()))
                    hat = joy.get_hat(0) if joy.get_numhats() else (0, 0)
                    self._publish(connected=True, axes=axes, buttons=buttons, hat=hat,
                                  name=joy.get_name(), guid=joy.get_guid(), error="")
            except Exception as e:
                if joy is not None:
                    try:
                        joy.quit()
                    except Exception:
                        pass
                joy = None
                last_scan = time.monotonic()  # 1 秒后再试，避免高频闪断
                self._publish(connected=False, axes=(), buttons=(), error=f"手柄读取失败: {e}")
            time.sleep(self._interval)


def normalized(cal: Optional[Calibration], pad: PadState) -> dict:
    """按标定把手柄原始轴映射成物理量（供 UI 预览与标定校验）。"""
    if cal is None or not pad.connected or not pad.axes:
        return {"ok": False, "wheel_deg": 0.0, "steer": 0.0, "throttle": 0.0, "brake": 0.0}
    try:
        raw_wheel = pad.axes[cal.wheel.axis]
        raw_thr = pad.axes[cal.throttle.axis]
        raw_brk = pad.axes[cal.brake.axis]
    except IndexError:
        return {"ok": False, "wheel_deg": 0.0, "steer": 0.0, "throttle": 0.0, "brake": 0.0}
    steer = cal.wheel.norm(raw_wheel)
    return {
        "ok": True,
        "raw": {"wheel": raw_wheel, "throttle": raw_thr, "brake": raw_brk},
        "steer": steer,
        "throttle": cal.throttle.norm(raw_thr),
        "brake": cal.brake.norm(raw_brk),
    }
