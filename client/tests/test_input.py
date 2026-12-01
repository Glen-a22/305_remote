"""输入合成安全测试：挡位使能、键盘量不残留。"""

from __future__ import annotations

import time
from pathlib import Path

from rdhost.config import load_config
from rdhost.input import InputManager
from rdhost.model import Gear

ROOT = Path(__file__).resolve().parent.parent
TICK = 0.05


def make(source: str = "keyboard") -> tuple[InputManager, object]:
    cfg = load_config(ROOT / "config" / "host.yaml")
    cfg.input.source = source
    return InputManager(cfg, None), cfg


def advance(im: InputManager, t0: float, seconds: float):
    t = t0
    snap = im.snapshot(t)
    end = t0 + seconds
    while t < end:
        t += TICK
        snap = im.snapshot(t)
    return snap, t


def test_neutral_ignores_throttle():
    """空挡踩油门：不给油、没有 DEADMAN。"""
    im, _ = make()
    im.set_gear("neutral")
    im.set_key("w", True)
    snap, t = advance(im, time.monotonic(), 0.6)
    assert snap.gear == Gear.NEUTRAL
    assert snap.deadman is False
    assert snap.throttle == 0.0
    assert im.kb_throttle == 0.0


def test_forward_gear_enables_throttle():
    im, _ = make()
    im.set_gear("forward")
    im.set_key("w", True)
    snap, t = advance(im, time.monotonic(), 0.6)
    assert snap.gear == Gear.FORWARD
    assert snap.deadman is True
    assert snap.throttle > 0.3
    assert snap.reverse is False


def test_reverse_gear_sets_reverse_flag():
    im, _ = make()
    im.set_gear("reverse")
    im.set_key("w", True)
    snap, t = advance(im, time.monotonic(), 0.4)
    assert snap.reverse is True
    assert snap.deadman is True


def test_shifting_to_neutral_zeroes_keyboard_motion():
    """行驶中回空挡：油门/方向立即归零，防止旧值残留。"""
    im, _ = make()
    im.set_gear("forward")
    im.set_key("w", True)
    im.set_key("a", True)
    snap, t = advance(im, time.monotonic(), 0.5)
    assert snap.throttle > 0.3 and snap.steer_norm > 0.3

    im.set_gear("neutral")
    snap, t = advance(im, t, 0.1)
    assert snap.throttle == 0.0
    assert snap.steer_norm == 0.0
    assert im.kb_throttle == 0.0
    assert not im._keys.get("w")


def test_keyboard_throttle_cleared_on_source_switch():
    im, cfg = make("keyboard")
    t0 = time.monotonic()
    im.set_gear("forward")
    im.set_key("w", True)
    snap, t = advance(im, t0, 0.5)
    assert snap.throttle > 0.3

    cfg.input.source = "gamepad"  # 没有手柄 → source=NONE
    snap, t = advance(im, t, 0.2)
    assert snap.throttle == 0.0
    assert im.kb_throttle == 0.0


def test_gamepad_pedals_visible_in_forward():
    """手柄踏板在前进挡可见；空挡时应为 0（不给油）。"""
    from rdhost.gamepad import Calibration
    from rdhost.model import InputSource, PadState

    class FakeReader:
        calibration = Calibration.defaults()

        def snapshot(self) -> PadState:
            # A2=油门踩到底(-1)，A3=刹车松开(+1)
            return PadState(connected=True, name="G29", axes=(0.0, 1.0, -1.0, 1.0),
                            buttons=(0,) * 16, poll_age_ms=5)

    cfg = load_config(ROOT / "config" / "host.yaml")
    cfg.input.source = "auto"
    im = InputManager(cfg, FakeReader())

    im.set_gear("forward")
    snap = im.snapshot(time.monotonic())
    assert snap.source == InputSource.GAMEPAD
    assert snap.deadman is True
    assert snap.throttle == 1.0
    assert snap.brake == 0.0

    im.set_gear("neutral")
    snap = im.snapshot(time.monotonic() + 0.1)
    assert snap.deadman is False
    assert snap.throttle == 0.0
