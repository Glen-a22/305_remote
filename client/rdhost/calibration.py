"""G29 标定向导：线性学到 轴→物理量 的映射，结果存 `config/g29.json`。

步骤（10 步，倒挡/急停可跳过）：方向盘左满 → 回正 → 右满 → 油门到底 → 松油门
→ 刹车到底 → 松刹车 → 死守键 → 急停键（可跳）→ 倒挡（可跳）。
"""

from __future__ import annotations

import statistics
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from .gamepad import Calibration, GamepadReader, PedalCal, WheelCal
from .model import PadState

MAX_SAMPLES = 60
MIN_SAMPLES = 4
HOLD_S = 0.45

STEPS: list[dict] = [
    {"key": "wheel_left", "title": "方向盘向左打满", "hint": "打满并保持约 1 秒，再点“下一步”", "skip": False, "mode": "extreme"},
    {"key": "wheel_center", "title": "方向盘回正", "hint": "松手让方向盘自然回中", "skip": False, "mode": "rest"},
    {"key": "wheel_right", "title": "方向盘向右打满", "hint": "打满并保持约 1 秒", "skip": False, "mode": "extreme"},
    {"key": "throttle_full", "title": "油门踩到底", "hint": "踩到底并保持约 1 秒", "skip": False, "mode": "extreme"},
    {"key": "throttle_rest", "title": "松开油门", "hint": "完全松开", "skip": False, "mode": "rest"},
    {"key": "brake_full", "title": "刹车踩到底", "hint": "踩到底并保持约 1 秒", "skip": False, "mode": "extreme"},
    {"key": "brake_rest", "title": "松开刹车", "hint": "完全松开", "skip": False, "mode": "rest"},
    {"key": "deadman", "title": "按下死守键", "hint": "按住任意一个方向盘按键（建议 L2/R2）", "skip": False, "mode": "buttons"},
    {"key": "estop", "title": "按下急停键（可跳过）", "hint": "任选一个平时不会误触的按键", "skip": True, "mode": "buttons"},
    {"key": "reverse", "title": "挂入倒挡（可跳过）", "hint": "把排挡杆拉到 R，或按一个专用键", "skip": True, "mode": "buttons"},
]


class CalibrationWizard:
    def __init__(self, reader: GamepadReader, path: Path):
        self.reader = reader
        self.path = path
        self.active = False
        self.step_index = 0
        self.message = ""
        self.error = ""
        self.note = ""
        self.last_rep = ""
        self.skipped: set[str] = set()
        self.step_samples: list[tuple[tuple[float, ...], tuple[int, ...]]] = []
        self.step_rep: dict[str, Optional[tuple[tuple[float, ...], tuple[int, ...]]]] = {}
        self._baseline: Optional[tuple[float, ...]] = None
        self._ready_since: Optional[float] = None
        self._ready = False
        self._auto = True

    # ---- 控制 ----
    def start(self) -> None:
        self.active = True
        self.step_index = 0
        self.message = ""
        self.error = ""
        self.note = ""
        self.last_rep = ""
        self.skipped.clear()
        self.step_rep.clear()
        self.step_samples.clear()
        pad = self.reader.snapshot()
        self._baseline = pad.axes if (pad.connected and pad.axes) else None
        self._ready_since = None
        self._ready = False

    def cancel(self) -> None:
        self.active = False
        self.message = "已取消"
        self.step_samples.clear()

    def tick(self, pad: PadState, now: float | None = None) -> None:
        if not self.active:
            return
        now = now or time.monotonic()
        if self._baseline is None and pad.connected and pad.axes:
            self._baseline = pad.axes
        if not pad.connected:
            self.message = "手柄未连接"
            return
        self.step_samples.append((pad.axes, pad.buttons))
        if len(self.step_samples) > MAX_SAMPLES:
            del self.step_samples[0]
        step = STEPS[self.step_index]
        ready = self._is_ready(step, pad.axes, pad.buttons)
        if ready != self._ready:
            self._ready = ready
            self._ready_since = now if ready else None
        elif (ready and self._ready_since and now - self._ready_since > HOLD_S
              and self._auto and STEPS[self.step_index]["key"] != "wheel_right"):
            # 右满不与左满自动区分（仍可能按在左满），改为手动“下一步”
            self.advance()

    def set_auto(self, auto: bool) -> None:
        self._auto = bool(auto)

    # ---- 判断是否到位 ----
    def _is_ready(self, step: dict, axes: tuple[float, ...], buttons: tuple[int, ...]) -> bool:
        key = step["key"]
        base = self._baseline or ()
        if key in ("deadman", "estop", "reverse"):
            # 必须是本步“新按下”的键，避免上一步仍按住的键被误记
            if not buttons or len(self.step_samples) < 2:
                return False
            first = self.step_samples[0][1]
            m = min(len(first), len(buttons))
            return any(buttons[i] and not first[i] for i in range(m))
        if not axes:
            return False
        if self.step_index == 0 and not base:
            return False
        if key in ("wheel_left",):
            if not base:
                return False
            return any(abs(a - b) > 0.5 for a, b in zip(axes, base))
        if key in ("throttle_full", "brake_full"):
            if not base:
                return False
            return any(abs(a - b) > 0.25 for a, b in zip(axes, base))
        if key in ("wheel_right",):
            if not base:
                return False
            return any(abs(b - a) > 0.5 for a, b in zip(axes, base))
        # 回中/松开类：全部轴接近基线
        if not base:
            return False
        return all(abs(a - b) < 0.25 for a, b in zip(axes, base))

    # ---- 步进 ----
    def advance(self, skip: bool = False) -> bool:
        """记录当前步并进入下一步；最后一步时完成标定并返回 True。"""
        if not self.active:
            return False
        step = STEPS[self.step_index]
        if skip and not step["skip"]:
            self.error = f"“{step['title']}”不能跳过"
            return False
        rep = None if skip else self._representative(step.get("mode", "extreme"))
        if not skip and rep is None:
            self.error = f"“{step['title']}”采样不足，请保持该动作后再试"
            return False
        if rep is not None:
            axes, _ = rep
            self.last_rep = " ".join(f"A{i}={v:+.2f}" for i, v in enumerate(axes))
        self.step_rep[step["key"]] = rep
        if skip:
            self.skipped.add(step["key"])
        self.error = ""
        self.step_index += 1
        self.step_samples.clear()
        self._ready = False
        self._ready_since = None
        if self.step_index >= len(STEPS):
            return self._finish()
        return False

    def _representative(self, mode: str = "extreme") -> Optional[tuple[tuple[float, ...], tuple[int, ...]]]:
        if len(self.step_samples) < MIN_SAMPLES:
            return None
        axes_list = [s[0] for s in self.step_samples]
        buttons_list = [s[1] for s in self.step_samples]
        n_axes = min(len(a) for a in axes_list)
        base = self._baseline or axes_list[0]
        med = []
        for i in range(n_axes):
            vals = [a[i] for a in axes_list]
            if mode == "rest":
                # 回中/松开：取中位数，避免手抖取到极值
                med.append(round(statistics.median(vals), 4))
            else:
                # 打满/踩到底：取"离基线最远"的极值，按下后再松脚也能捕获
                lo, hi = min(vals), max(vals)
                b = base[i] if i < len(base) else vals[0]
                med.append(round(hi if abs(hi - b) >= abs(lo - b) else lo, 4))
        series = tuple(med)
        n_btn = min(len(b) for b in buttons_list) if buttons_list else 0
        btn = tuple(int(any(b[i] for b in buttons_list)) for i in range(n_btn))
        return series, btn

    def _finish(self) -> bool:
        self.active = False
        try:
            cal = self._derive()
        except ValueError as e:
            self.error = str(e)
            self.message = "标定失败，请重新开始"
            return False
        errs = cal.validate()
        if errs:
            self.error = "; ".join(errs)
            self.message = "标定失败，请重新开始"
            return False
        cal.save(self.path)
        self.reader.set_calibration(cal)
        self.message = "标定完成，已保存"
        return True

    def _derive(self) -> Calibration:
        reps = {k: v for k, v in self.step_rep.items() if v is not None}
        required = ["wheel_left", "wheel_center", "wheel_right",
                    "throttle_full", "throttle_rest", "brake_full", "brake_rest", "deadman"]
        missing = [k for k in required if k not in reps]
        if missing:
            raise ValueError("缺少标定步骤: " + ", ".join(missing))

        left_ax, _ = reps["wheel_left"]
        center_ax, _ = reps["wheel_center"]
        right_ax, _ = reps["wheel_right"]
        n = min(len(left_ax), len(center_ax), len(right_ax))
        if n == 0:
            raise ValueError("未读到任何轴数据")

        # 方向盘轴：左右差值最大的轴
        wheel_axis = max(range(n), key=lambda i: abs(left_ax[i] - right_ax[i]))
        if abs(left_ax[wheel_axis] - right_ax[wheel_axis]) < 0.5:
            raise ValueError("方向盘行程过小：请打满左/右，或踏板未接好")
        wheel = WheelCal(axis=wheel_axis, center=center_ax[wheel_axis],
                         left=left_ax[wheel_axis], right=right_ax[wheel_axis])

        def ranges(full_key: str, rest_key: str) -> dict[int, float]:
            full_ax, _ = reps[full_key]
            rest_ax, _ = reps[rest_key]
            m = min(len(full_ax), len(rest_ax))
            return {i: abs(full_ax[i] - rest_ax[i]) for i in range(m)}

        def fmt(r: dict[int, float]) -> str:
            return " ".join(f"A{i}={v:.2f}" for i, v in sorted(r.items()))

        thr_all = {i: v for i, v in ranges("throttle_full", "throttle_rest").items()
                   if i != wheel_axis}
        if not thr_all:
            raise ValueError("轴数量不足，无法区分踏板")
        thr_axis = max(thr_all, key=thr_all.get)
        if thr_all[thr_axis] < 0.15:
            raise ValueError(f"未检测到油门行程（各轴变化 {fmt(thr_all)}）。"
                             f"请把油门踩到底、保持约 1 秒再点“下一步”")
        full_thr, _ = reps["throttle_full"]
        rest_thr, _ = reps["throttle_rest"]
        throttle = PedalCal(axis=thr_axis, rest=rest_thr[thr_axis], full=full_thr[thr_axis])

        brk_all = {i: v for i, v in ranges("brake_full", "brake_rest").items()
                   if i != wheel_axis}
        if not brk_all:
            raise ValueError("轴数量不足，无法区分刹车")
        # 优先选与油门不同的轴（分离踏板）；只有都不动时才按组合踏板处理
        separate = {i: v for i, v in brk_all.items() if i != thr_axis and v >= 0.15}
        brk_axis = max(separate, key=separate.get) if separate else thr_axis
        if brk_all[brk_axis] < 0.15:
            raise ValueError(f"未检测到刹车行程（各轴变化 {fmt(brk_all)}）。"
                             f"请把刹车踩到底、保持约 1 秒再点“下一步”")
        full_brk, _ = reps["brake_full"]
        rest_brk, _ = reps["brake_rest"]
        brake = PedalCal(axis=brk_axis, rest=rest_brk[brk_axis], full=full_brk[brk_axis])

        if brk_axis == thr_axis:
            # G29 组合踏板：油门/刹车共用一根轴、方向相反
            if ((throttle.full - throttle.rest) * (brake.full - brake.rest)) >= 0:
                raise ValueError(
                    "检测到组合踏板（油门/刹车同一根轴），但两次踩下的方向相同，无法区分；"
                    "请确认没有踩错，或在 Logitech G HUB 里切换为分离踏板后重试")
            self.note = f"组合踏板模式：油门/刹车共用 A{thr_axis}，已自动适配"

        buttons: dict[str, Optional[int]] = {}
        for name in ("deadman", "estop", "reverse"):
            rep = reps.get(name)
            if rep is None:
                buttons[name] = None
                continue
            _, btn = rep
            pressed = [i for i, v in enumerate(btn) if v]
            buttons[name] = pressed[-1] if pressed else None
        if buttons.get("deadman") is None:
            raise ValueError("未捕获死守键：请按住一个方向盘按键再点下一步")

        pad = self.reader.snapshot()
        return Calibration(
            device=pad.name or "unknown",
            guid=pad.guid or "",
            created_at=datetime.now().isoformat(timespec="seconds"),
            wheel=wheel, throttle=throttle, brake=brake, buttons=buttons,
        )

    # ---- 状态输出 ----
    def as_dict(self) -> dict:
        step = STEPS[self.step_index] if self.active else None
        return {
            "active": self.active,
            "step": self.step_index,
            "total": len(STEPS),
            "title": step["title"] if step else "",
            "hint": step["hint"] if step else "",
            "key": step["key"] if step else "",
            "skip_allowed": bool(step and step["skip"]),
            "ready": self._ready,
            "samples": len(self.step_samples),
            "message": self.message,
            "error": self.error,
            "note": self.note,
            "last_rep": self.last_rep,
            "skipped": sorted(self.skipped),
            "calibrated": self.reader.calibration is not None,
            "path": str(self.path),
        }
