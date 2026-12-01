"""输入合成：G29 + 键盘 + UI 死守键，带安全降级。"""

from __future__ import annotations

import time

from .config import Config
from .gamepad import Calibration, GamepadReader, normalized
from .model import Gear, InputSnapshot, InputSource, PadState


class InputManager:
    """把多路输入合成一个快照，控制环只读这个快照。

    安全规则：
    * 手柄未标定 / 未连接 / 线程停更 >500ms 时**不产生死守**；
    * UI 失焦会清掉 UI 死守与键盘量（物理手柄仍有效，因为是真按住）；
    * 键盘量按 dt 积分并限幅，松键自动回中，不会粘住。
    """

    def __init__(self, cfg: Config, reader: GamepadReader | None,
                 shifter=None):
        self.cfg = cfg
        self.reader = reader
        self.shifter = shifter          # ShifterMap | None
        self._keys: dict[str, bool] = {}
        self.gear: Gear = Gear.NEUTRAL
        self.gear_label = "空挡"
        self.ui_focused = True
        self.kb_steer = 0.0
        self.kb_throttle = 0.0
        self.kb_brake = 0.0
        self.kb_reverse = False
        self._last_t = time.monotonic()
        self._deadman_btn: int | None = None
        self._estop_btn: int | None = None
        self._reverse_btn: int | None = None
        self._refresh_calibration()

    # ---- UI / 键盘事件 ----
    def set_key(self, key: str, down: bool) -> None:
        self._keys[key] = down
        if key == "r" and down:
            self.kb_reverse = not self.kb_reverse

    def release_keys(self) -> None:
        self._keys.clear()

    def reset_motion(self) -> None:
        """清零键盘量并松开方向/油门/刹车键（保留空格死守）。

        切换输入源、松开死守、页面失焦时必须调用：否则残留的键盘油门会在
        重新接管时直接以旧值起步（实车实测过这个安全隐患）。
        """
        self.kb_steer = 0.0
        self.kb_throttle = 0.0
        self.kb_brake = 0.0
        self.kb_reverse = False
        for k in ("w", "a", "s", "d", "r"):
            self._keys.pop(k, None)

    def set_gear(self, value: str | Gear) -> Gear:
        """切换挡位。空挡立即断开动力使能（等价于松开死守）。"""
        gear = value if isinstance(value, Gear) else Gear.parse(str(value))
        self.gear = gear
        if gear == Gear.NEUTRAL:
            self.reset_motion()
        return gear

    def set_focus(self, focused: bool) -> None:
        self.ui_focused = bool(focused)
        if not focused:
            self.reset_motion()

    def calibrated(self) -> bool:
        return self.reader is not None and self.reader.calibration is not None

    def _refresh_calibration(self) -> None:
        cal = self.reader.calibration if self.reader else None
        self._deadman_btn = cal.buttons.get("deadman") if cal else None
        self._estop_btn = cal.buttons.get("estop") if cal else None
        self._reverse_btn = cal.buttons.get("reverse") if cal else None

    # ---- 主入口 ----
    def snapshot(self, now: float | None = None) -> InputSnapshot:
        now = now or time.monotonic()
        dt = min(0.2, max(0.0, now - self._last_t))
        self._last_t = now
        self._refresh_calibration()

        cal: Calibration | None = self.reader.calibration if self.reader else None
        pad: PadState = self.reader.snapshot() if self.reader else PadState()
        pad_fresh = pad.connected and 0 <= pad.poll_age_ms < 500
        want = self.cfg.input.source
        if want == "keyboard":
            source = InputSource.KEYBOARD
        elif want == "gamepad":
            source = InputSource.GAMEPAD if (pad_fresh and cal) else InputSource.NONE
        else:  # auto
            source = InputSource.GAMEPAD if (pad_fresh and cal) else InputSource.KEYBOARD

        snap = InputSnapshot(
            source=source,
            gear=self.gear,
            gear_label=self.gear_label,
            gamepad_connected=pad.connected,
            calibrated=cal is not None,
        )

        # 排挡杆优先：挡杆位置直接决定挡位；没学习映射时退回 UI/键盘挡位
        if self.shifter is not None and self.shifter.valid():
            if source == InputSource.GAMEPAD:
                pressed = [i for i, v in enumerate(pad.buttons) if v]
                g, label = self.shifter.gear_for(pressed)
                self.gear, self.gear_label = g, label
            else:
                self.gear, self.gear_label = Gear.NEUTRAL, "空挡"
            snap.gear = self.gear
            snap.gear_label = self.gear_label
        else:
            self.gear_label = self.gear.label
            snap.gear_label = self.gear_label

        # 键盘积分（只在键盘源或作为回退时推进）
        if source == InputSource.KEYBOARD:
            k = self.cfg.input.keyboard
            steer_input = (1.0 if self._keys.get("a") else 0.0) - (1.0 if self._keys.get("d") else 0.0)
            steer_rate = k.steer_rate * (1.6 if self._keys.get("shift") else 1.0)
            self.kb_steer += steer_input * steer_rate * dt
            if not steer_input:
                # 松键回中：每秒 1.6 满量程
                step = 1.6 * dt
                self.kb_steer = 0.0 if abs(self.kb_steer) <= step else self.kb_steer - step * (1 if self.kb_steer > 0 else -1)
            self.kb_steer = max(-1.0, min(1.0, self.kb_steer))
            thr_rate = k.throttle_rate
            self.kb_throttle = max(0.0, min(1.0, self.kb_throttle + dt * thr_rate *
                                             (1 if self._keys.get("w") else -1 if self._keys.get("s") else 0)))
            self.kb_brake = max(0.0, min(1.0, self.kb_brake + dt * k.brake_rate *
                                        (1 if self._keys.get("s") else -1)))
            snap.steer_norm = self.kb_steer
            snap.throttle = self.kb_throttle
            snap.brake = self.kb_brake
            snap.reverse = self.gear == Gear.REVERSE
        elif source == InputSource.GAMEPAD and cal:
            n = normalized(cal, pad)
            if n.get("ok"):
                dz = self.cfg.control.steer_deadzone
                steer = n["steer"]
                snap.steer_norm = 0.0 if abs(steer) < dz else max(-1.0, min(1.0, steer))
                thr = n["throttle"]
                snap.throttle = 0.0 if thr < self.cfg.control.throttle_deadzone else thr
                snap.brake = n["brake"]
                snap.reverse = self.gear == Gear.REVERSE
                snap.wheel_deg = snap.steer_norm * self.cfg.control.wheel_range_deg
            self._refresh_calibration()
            snap.calibrated = True
        else:
            # 无输入源：一切归零
            snap.steer_norm = 0.0
            snap.throttle = 0.0
            snap.brake = 0.0
            snap.reverse = False
            if self.cfg.input.source == "gamepad":
                snap.deadman_reason = "手柄未连接或未标定"
            else:
                snap.deadman_reason = "无输入源"

        # 挡位即动力使能：空挡 = 无 DEADMAN，油门/刹车一律无效
        snap.deadman = self.gear != Gear.NEUTRAL
        if not snap.deadman:
            self.reset_motion()
            snap.throttle = 0.0
            snap.brake = 0.0
            snap.speed_mps = 0.0
            if not snap.deadman_reason:
                snap.deadman_reason = "空挡：挂前进/后退才能给油"


        # 安全兜底：非键盘源 / 未按死守时，键盘累加量必须清零，避免旧值残留。
        # 手柄踏板是实时物理量，不随死守清零（否则 UI 无法做踏板自检）；
        # 真正是否生效由控制层决定：非 REMOTE / 松开死守时一律输出零速。
        if source != InputSource.KEYBOARD:
            self.reset_motion()
        if not snap.deadman and source == InputSource.KEYBOARD:
            self.reset_motion()
            snap.steer_norm = 0.0
            snap.throttle = 0.0
            snap.brake = 0.0
            snap.reverse = False
            snap.wheel_deg = 0.0

        snap.speed_mps = snap.throttle * self.cfg.control.max_speed_mps
        return snap
