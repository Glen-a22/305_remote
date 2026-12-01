"""排挡杆映射、学习向导与输入合成测试。"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from rdhost.config import load_config
from rdhost.gamepad import Calibration
from rdhost.input import InputManager
from rdhost.model import Gear, PadState
from rdhost.shifter import ShifterMap, ShifterWizard, STEP_LABELS

ROOT = Path(__file__).resolve().parent.parent


def pad(buttons: tuple[int, ...]) -> PadState:
    return PadState(connected=True, name="G29", axes=(0.0, 1.0, 1.0, 1.0),
                    buttons=buttons, poll_age_ms=5)


def test_map_gear_for():
    m = ShifterMap(forward={14: "3挡", 15: "4挡"}, reverse={19: "倒挡"})
    assert m.gear_for([14]) == (Gear.FORWARD, "3挡")
    assert m.gear_for([15]) == (Gear.FORWARD, "4挡")
    assert m.gear_for([19]) == (Gear.REVERSE, "倒挡")
    assert m.gear_for([]) == (Gear.NEUTRAL, "空挡")
    assert m.valid()


def test_map_any_forward_gear_button():
    """只学了 1 挡时，2-6 挡按键也应判为前进，而不是空挡。"""
    m = ShifterMap(forward={14: "前进"}, reverse={15: "倒挡"})
    assert m.gear_for([16]) == (Gear.FORWARD, "前进")
    assert m.gear_for([19]) == (Gear.FORWARD, "前进")
    assert m.gear_for([15]) == (Gear.REVERSE, "倒挡")
    assert m.gear_for([]) == (Gear.NEUTRAL, "空挡")


def test_map_save_load(tmp_path: Path):
    path = tmp_path / "shifter.json"
    m = ShifterMap(forward={14: "1挡"}, reverse={19: "倒挡"})
    m.save(path)
    loaded = ShifterMap.load(path)
    assert loaded is not None and loaded.forward == {14: "1挡"} and loaded.reverse == {19: "倒挡"}
    assert json.loads(path.read_text(encoding="utf-8"))["reverse"] == {"19": "倒挡"}


def test_map_invalid_file(tmp_path: Path):
    path = tmp_path / "shifter.json"
    path.write_text("{bad", encoding="utf-8")
    assert ShifterMap.load(path) is None


def test_wizard_learns_three_positions(tmp_path: Path):
    path = tmp_path / "shifter.json"
    wiz = ShifterWizard(path)
    wiz.start()
    # 前进挡按钮 14
    wiz.tick(pad(tuple(1 if j == 14 else 0 for j in range(32))))
    assert wiz.advance() is False and wiz.error == ""
    # 倒挡按钮 19
    wiz.tick(pad(tuple(1 if j == 19 else 0 for j in range(32))))
    assert wiz.advance() is False and wiz.error == ""
    # 空挡：无按键
    wiz.tick(pad((0,) * 32))
    assert wiz.advance() is True
    m = ShifterMap.load(path)
    assert m is not None
    assert m.forward == {14: "前进"}
    assert m.reverse == {19: "倒挡"}


def test_wizard_neutral_rejects_pressed_button(tmp_path: Path):
    wiz = ShifterWizard(tmp_path / "shifter.json")
    wiz.start()
    wiz.tick(pad(tuple(1 if j == 14 else 0 for j in range(32))))
    wiz.advance()
    wiz.tick(pad(tuple(1 if j == 19 else 0 for j in range(32))))
    wiz.advance()
    wiz.tick(pad(tuple(1 if j == 14 else 0 for j in range(32))))
    assert wiz.advance() is False
    assert "空挡不应有按键" in wiz.error


def test_wizard_requires_button(tmp_path: Path):
    wiz = ShifterWizard(tmp_path / "shifter.json")
    wiz.start()
    wiz.tick(pad((0,) * 32))
    assert wiz.advance() is False
    assert "没有检测到按键" in wiz.error


class FakeReader:
    def __init__(self, pad_state: PadState):
        self.calibration = Calibration.defaults()
        self._pad = pad_state

    def snapshot(self) -> PadState:
        return self._pad


def make_inputs(pad_state: PadState, shifter: ShifterMap | None) -> InputManager:
    cfg = load_config(ROOT / "config" / "host.yaml")
    cfg.input.source = "auto"
    return InputManager(cfg, FakeReader(pad_state), shifter)


def test_input_uses_shifter_buttons():
    m = ShifterMap(forward={14: "3挡"}, reverse={19: "倒挡"})

    im = make_inputs(pad(tuple(1 if j == 14 else 0 for j in range(32))), m)
    snap = im.snapshot(time.monotonic())
    assert snap.gear == Gear.FORWARD
    assert snap.gear_label == "3挡"
    assert snap.deadman is True

    im = make_inputs(pad(tuple(1 if j == 19 else 0 for j in range(32))), m)
    snap = im.snapshot(time.monotonic())
    assert snap.gear == Gear.REVERSE
    assert snap.gear_label == "倒挡"

    im = make_inputs(pad((0,) * 32), m)
    snap = im.snapshot(time.monotonic())
    assert snap.gear == Gear.NEUTRAL
    assert snap.deadman is False


def test_input_falls_back_to_ui_gear_without_shifter():
    im = make_inputs(pad((0,) * 32), None)
    im.set_gear("forward")
    snap = im.snapshot(time.monotonic())
    assert snap.gear == Gear.FORWARD
    assert snap.gear_label == "前进"
