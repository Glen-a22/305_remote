"""G29 标定推导与持久化测试（不依赖真实手柄）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from rdhost.calibration import CalibrationWizard
from rdhost.gamepad import Calibration, PedalCal, WheelCal
from rdhost.model import PadState


class FakeReader:
    def __init__(self) -> None:
        self.calibration = None

    def snapshot(self) -> PadState:
        return PadState(connected=True, name="G29 Driving Force Racing Wheel",
                        guid="0300abc", axes=(0.0, 0.0, 0.0, 0.0),
                        buttons=(0,) * 8, hat=(0, 0))

    def set_calibration(self, cal) -> None:
        self.calibration = cal


ZERO8 = (0,) * 8


def reps() -> dict:
    return {
        "wheel_left": ((-1.0, 0.0, 0.0, 0.0), ZERO8),
        "wheel_center": ((0.0, 0.0, 0.0, 0.0), ZERO8),
        "wheel_right": ((1.0, 0.0, 0.0, 0.0), ZERO8),
        "throttle_full": ((0.0, -1.0, 0.0, 0.0), ZERO8),
        "throttle_rest": ((0.0, 0.0, 0.0, 0.0), ZERO8),
        "brake_full": ((0.0, 0.0, -1.0, 0.0), ZERO8),
        "brake_rest": ((0.0, 0.0, 0.0, 0.0), ZERO8),
        "deadman": ((0.0, 0.0, 0.0, 0.0), (0, 0, 0, 0, 1, 0, 0, 0)),
        "estop": ((0.0, 0.0, 0.0, 0.0), (0, 0, 0, 0, 0, 1, 0, 0)),
        "reverse": ((0.0, 0.0, 0.0, 0.0), (0, 0, 0, 0, 0, 0, 1, 0)),
    }


def test_derive_axes_and_buttons(tmp_path: Path):
    reader = FakeReader()
    wiz = CalibrationWizard(reader, tmp_path / "g29.json")
    wiz.step_rep = reps()
    cal = wiz._derive()
    assert cal.wheel.axis == 0
    assert cal.throttle.axis == 1
    assert cal.brake.axis == 2
    assert cal.buttons == {"deadman": 4, "estop": 5, "reverse": 6}
    assert cal.device.startswith("G29")

    assert cal.wheel.norm(-1.0) == pytest.approx(1.0)    # 左正
    assert cal.wheel.norm(1.0) == pytest.approx(-1.0)    # 右负
    assert cal.wheel.norm(0.0) == pytest.approx(0.0)
    assert cal.throttle.norm(-1.0) == pytest.approx(1.0)
    assert cal.throttle.norm(0.0) == pytest.approx(0.0)
    assert cal.brake.norm(-1.0) == pytest.approx(1.0)
    assert cal.validate() == []


def test_inverted_wheel_is_normalized(tmp_path: Path):
    reader = FakeReader()
    wiz = CalibrationWizard(reader, tmp_path / "g29.json")
    r = reps()
    r["wheel_left"] = ((1.0, 0.0, 0.0, 0.0), ZERO8)   # 轴反向
    r["wheel_right"] = ((-1.0, 0.0, 0.0, 0.0), ZERO8)
    wiz.step_rep = r
    cal = wiz._derive()
    assert cal.wheel.norm(1.0) == pytest.approx(1.0)    # 物理左仍然为正
    assert cal.wheel.norm(-1.0) == pytest.approx(-1.0)


def test_defaults_are_safe_at_rest():
    """内置默认映射：静止（轴读 0 或 +1）时不能给出半油门/半刹车。"""
    cal = Calibration.defaults()
    assert cal.validate() == []
    # 实测轴序：A0 方向盘、A1 离合、A2 油门、A3 刹车
    assert (cal.wheel.axis, cal.throttle.axis, cal.brake.axis) == (0, 2, 3)
    assert cal.throttle.norm(0.0) == pytest.approx(0.0)
    assert cal.brake.norm(0.0) == pytest.approx(0.0)
    assert cal.throttle.norm(1.0) == pytest.approx(0.0)   # G29 松开在 +1
    assert cal.throttle.norm(-1.0) == pytest.approx(1.0)  # 踩到底
    assert cal.brake.norm(-1.0) == pytest.approx(1.0)
    assert cal.wheel.norm(0.0) == pytest.approx(0.0)
    assert cal.wheel.norm(-1.0) == pytest.approx(1.0)     # 左正


def test_representative_takes_extreme_for_full_and_median_for_rest(tmp_path: Path):
    """踩到底步骤取离基线最远的极值（按下后松脚也能捕获）；回中步骤取中位数。"""
    reader = FakeReader()
    wiz = CalibrationWizard(reader, tmp_path / "g29.json")
    wiz._baseline = (0.0, 1.0, 1.0, 1.0)
    # 油门从 1.0 踩到 -0.9 又松开：5 个采样里只有 2 个是踩下状态
    wiz.step_samples = [
        ((0.0, 1.0, 1.0, 1.0), ZERO8),
        ((0.0, -0.9, 1.0, 1.0), ZERO8),
        ((0.0, -0.9, 1.0, 1.0), ZERO8),
        ((0.0, 1.0, 1.0, 1.0), ZERO8),
        ((0.0, 1.0, 1.0, 1.0), ZERO8),
    ]
    rep, _ = wiz._representative("extreme")
    assert rep[1] == pytest.approx(-0.9)

    rep_rest, _ = wiz._representative("rest")
    assert rep_rest[1] == pytest.approx(1.0)  # 中位数仍在松开位置


def test_derive_supports_combined_pedals(tmp_path: Path):
    """G29 常见组合踏板：油门/刹车共用一根轴、方向相反。"""
    reader = FakeReader()
    wiz = CalibrationWizard(reader, tmp_path / "g29.json")
    r = reps()
    r["throttle_full"] = ((0.0, -1.0, 0.0, 0.0), ZERO8)
    r["brake_full"] = ((0.0, 1.0, 0.0, 0.0), ZERO8)   # 同轴、反向
    wiz.step_rep = r
    cal = wiz._derive()
    assert cal.throttle.axis == cal.brake.axis == 1
    assert cal.validate() == []
    assert cal.throttle.norm(-1.0) == pytest.approx(1.0)
    assert cal.brake.norm(1.0) == pytest.approx(1.0)
    assert cal.throttle.norm(1.0) == pytest.approx(0.0)
    assert cal.brake.norm(-1.0) == pytest.approx(0.0)
    assert "组合踏板" in wiz.note


def test_derive_rejects_combined_same_direction(tmp_path: Path):
    reader = FakeReader()
    wiz = CalibrationWizard(reader, tmp_path / "g29.json")
    r = reps()
    r["throttle_full"] = ((0.0, -1.0, 0.0, 0.0), ZERO8)
    r["brake_full"] = ((0.0, -1.0, 0.0, 0.0), ZERO8)  # 同轴同向，无法区分
    wiz.step_rep = r
    with pytest.raises(ValueError, match="方向相同"):
        wiz._derive()


def test_small_pedal_range_is_accepted(tmp_path: Path):
    """踏板行程只有 0.2 时也应接受（旧阈值 0.3 会误报"未检测到踏板行程"）。"""
    reader = FakeReader()
    wiz = CalibrationWizard(reader, tmp_path / "g29.json")
    r = reps()
    r["throttle_full"] = ((0.0, -0.2, 0.0, 0.0), ZERO8)
    r["brake_full"] = ((0.0, 0.2, 0.0, 0.0), ZERO8)
    wiz.step_rep = r
    cal = wiz._derive()
    assert cal.validate() == []
    assert cal.throttle.norm(-0.2) == pytest.approx(1.0)
    assert cal.brake.norm(0.2) == pytest.approx(1.0)


def test_derive_requires_deadman(tmp_path: Path):
    reader = FakeReader()
    wiz = CalibrationWizard(reader, tmp_path / "g29.json")
    r = reps()
    r["deadman"] = ((0.0, 0.0, 0.0, 0.0), ZERO8)
    wiz.step_rep = r
    with pytest.raises(ValueError, match="死守"):
        wiz._derive()


def test_save_and_load_roundtrip(tmp_path: Path):
    cal = Calibration(device="G29", guid="g",
                      wheel=WheelCal(0, 0.01, -0.99, 0.99),
                      throttle=PedalCal(1, 0.0, -1.0),
                      brake=PedalCal(2, 0.0, -1.0),
                      buttons={"deadman": 4, "estop": None, "reverse": 13})
    path = tmp_path / "g29.json"
    cal.save(path)
    loaded, err = Calibration.load(path)
    assert err == ""
    assert loaded is not None
    assert loaded.device == "G29"
    assert loaded.buttons["estop"] is None
    assert loaded.brake.axis == 2


def test_load_rejects_broken_or_invalid_file(tmp_path: Path):
    path = tmp_path / "g29.json"
    path.write_text("{not json", encoding="utf-8")
    loaded, err = Calibration.load(path)
    assert loaded is None and "损坏" in err

    bad = Calibration(device="x", wheel=WheelCal(0, 0.0, 0.0, 0.0),
                      throttle=PedalCal(1, 0.0, -1.0), brake=PedalCal(2, 0.0, -1.0))
    bad.save(path)
    loaded, err = Calibration.load(path)
    assert loaded is None and "无效" in err


def test_advance_refuses_skip_on_required_step(tmp_path: Path):
    reader = FakeReader()
    wiz = CalibrationWizard(reader, tmp_path / "g29.json")
    wiz.active = True
    wiz.step_index = 0
    wiz.advance(skip=True)
    assert "不能跳过" in wiz.error


def test_button_ready_requires_new_press(tmp_path: Path):
    reader = FakeReader()
    wiz = CalibrationWizard(reader, tmp_path / "g29.json")
    wiz.step_index = 7  # deadman
    wiz.step_samples = [((0.0,) * 4, ZERO8), ((0.0,) * 4, (0, 0, 0, 0, 1, 0, 0, 0))]
    assert wiz._is_ready({"key": "deadman", "title": "", "hint": "", "skip": False},
                         (0.0,) * 4, (0, 0, 0, 0, 1, 0, 0, 0)) is True
    # 一开始就按着 → 不是本步新按下
    wiz.step_samples = [((0.0,) * 4, (0, 0, 0, 0, 1, 0, 0, 0)),
                        ((0.0,) * 4, (0, 0, 0, 0, 1, 0, 0, 0))]
    assert wiz._is_ready({"key": "deadman", "title": "", "hint": "", "skip": False},
                         (0.0,) * 4, (0, 0, 0, 0, 1, 0, 0, 0)) is False
