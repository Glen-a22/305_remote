"""控制环测试：接管门控、死守/断链/急停降级、组帧字段。"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from rdhost import protocol as P
from rdhost.config import load_config
from rdhost.control import ControlLoop
from rdhost.model import InputSnapshot, InputSource, Phase

ROOT = Path(__file__).resolve().parent.parent


class FakeLink:
    key = P.parse_key("rd-dev-key-change-me")

    def __init__(self) -> None:
        self.telemetry = None
        self.age = 0.0
        self.packets: list[bytes] = []

    def telemetry_age_ms(self, now=None) -> float:
        return self.age

    def send_control(self, packet: bytes) -> bool:
        self.packets.append(packet)
        return True


def tel(state=P.STATE_IDLE, speed=0, steer=0, can_age=20, fault=0) -> P.Telemetry:
    return P.Telemetry(0, speed, steer, 87, state, fault, can_age, 0, 0, 30, 40, seq=1)


def inp(deadman=True, steer=0.0, throttle=0.0, brake=0.0, reverse=False) -> InputSnapshot:
    return InputSnapshot(source=InputSource.KEYBOARD, deadman=deadman,
                         steer_norm=steer, throttle=throttle, brake=brake,
                         reverse=reverse)


def make_control() -> tuple[ControlLoop, FakeLink]:
    cfg = load_config(ROOT / "config" / "host.yaml")
    cfg.control.arm_timeout_ms = 500
    cfg.control.arm_hold_ms = 700
    cfg.control.estop_burst_ms = 500
    cfg.control.deadman_required = True
    cfg.control.require_video_for_arm = False
    link = FakeLink()
    return ControlLoop(cfg, link), link


def last_frame(link: FakeLink) -> P.Frame:
    return P.parse_control(link.packets[-1], link.key, 1).newest


# ---------------- 接管门控 ----------------

def test_arm_rejected_without_telemetry():
    ctrl, link = make_control()
    ok, why = ctrl.request_arm(inp())
    assert not ok and "遥测" in why
    assert ctrl.phase == Phase.MONITOR


def test_arm_rejected_without_deadman():
    ctrl, link = make_control()
    link.telemetry = tel()
    ok, why = ctrl.request_arm(inp(deadman=False))
    assert not ok and "挡" in why


@pytest.mark.parametrize("telemetry, keyword", [
    (tel(speed=500), "静止"),
    (tel(can_age=800), "底盘"),
    (tel(fault=1 << 5), "故障"),
    (tel(state=P.STATE_ARMED), "IDLE"),
    (tel(state=P.STATE_FAULT), "FAULT"),
])
def test_arm_gate_reasons(telemetry, keyword):
    ctrl, link = make_control()
    link.telemetry = telemetry
    ok, why = ctrl.request_arm(inp())
    assert not ok
    assert keyword in why


def test_arm_gate_rejects_stale_telemetry():
    ctrl, link = make_control()
    link.telemetry = tel()
    link.age = 5000
    ok, why = ctrl.request_arm(inp())
    assert not ok and "未更新" in why


# ---------------- 接管流程 ----------------

def test_arm_to_remote_and_command_fields():
    ctrl, link = make_control()
    link.telemetry = tel()
    ok, _ = ctrl.request_arm(inp())
    assert ok and ctrl.phase == Phase.ARMING

    packet, _ = ctrl.step(inp(throttle=1.0), force=True)
    frame = last_frame(link)
    # ARMING 阶段必须零速、mode=1、DEADMAN|ARM_REQ
    assert frame.speed_mmps == 0 and frame.steer_cdeg == 0
    assert frame.mode == 1
    assert frame.flags == P.FLAG_DEADMAN | P.FLAG_ARM_REQ

    link.telemetry = tel(state=P.STATE_REMOTE)
    ctrl.step(inp(steer=0.5, throttle=0.5), force=True)
    assert ctrl.phase == Phase.DRIVING
    f = last_frame(link)
    assert f.speed_mmps == 500
    assert f.steer_cdeg == 1500
    assert f.mode == 1
    assert f.flags & P.FLAG_DEADMAN and f.flags & P.FLAG_ARM_REQ


def test_brake_overrides_throttle():
    ctrl, link = make_control()
    link.telemetry = tel()
    ctrl.request_arm(inp())
    link.telemetry = tel(state=P.STATE_REMOTE)
    ctrl.step(inp(steer=0.2, throttle=0.8, brake=0.5), force=True)
    f = last_frame(link)
    assert f.speed_mmps == 0
    assert f.flags & P.FLAG_BRAKE


def test_reverse_clamped_to_vehicle_limit():
    ctrl, link = make_control()
    ctrl.cfg.control.max_reverse_mps = 0.4
    link.telemetry = tel()
    ctrl.request_arm(inp())
    link.telemetry = tel(state=P.STATE_REMOTE)
    ctrl.step(inp(steer=0.0, throttle=1.0, reverse=True), force=True)
    f = last_frame(link)
    assert f.speed_mmps == -400
    assert f.flags & P.FLAG_REVERSE


def test_neutral_keeps_remote_with_zero_speed():
    ctrl, link = make_control()
    link.telemetry = tel()
    ctrl.request_arm(inp())
    link.telemetry = tel(state=P.STATE_REMOTE)
    ctrl.step(inp(throttle=0.6), force=True)
    assert ctrl.phase == Phase.DRIVING

    ctrl.step(inp(deadman=False, throttle=0.6), force=True)
    assert ctrl.phase == Phase.DRIVING      # 空挡不自动退出
    f = last_frame(link)
    assert f.speed_mmps == 0                # 但速度必须为 0
    assert f.flags & P.FLAG_DEADMAN         # 持续 DEADMAN，车端保持 REMOTE
    assert f.mode == 1


def test_arm_timeout_reports_reason():
    ctrl, link = make_control()
    link.telemetry = tel()
    now = 1000.0
    ctrl.request_arm(inp(), now=now)
    ctrl.step(inp(), now=now + 0.6, force=True)
    assert ctrl.phase == Phase.MONITOR
    assert "接管超时" in ctrl.events.items[-1]["text"] or ctrl.block_reason


def test_arming_continues_after_gear_neutral():
    """接管请求发出后回空挡不取消，仍然继续到 REMOTE。"""
    ctrl, link = make_control()
    link.telemetry = tel()
    ctrl.request_arm(inp())
    ctrl.step(inp(deadman=False), force=True)
    assert ctrl.phase == Phase.ARMING

    link.telemetry = tel(state=P.STATE_REMOTE)
    ctrl.step(inp(deadman=False), force=True)
    assert ctrl.phase == Phase.DRIVING
    assert last_frame(link).flags & P.FLAG_DEADMAN


def test_telemetry_loss_during_driving_stops():
    ctrl, link = make_control()
    link.telemetry = tel()
    ctrl.request_arm(inp())
    link.telemetry = tel(state=P.STATE_REMOTE)
    ctrl.step(inp(throttle=0.5), force=True)
    assert ctrl.phase == Phase.DRIVING

    link.age = 5000
    ctrl.step(inp(throttle=0.5), force=True)
    assert ctrl.phase == Phase.MONITOR
    f = last_frame(link)
    assert f.speed_mmps == 0 and f.flags == 0


def test_vehicle_leaves_remote_drops_local_command():
    ctrl, link = make_control()
    link.telemetry = tel()
    ctrl.request_arm(inp())
    link.telemetry = tel(state=P.STATE_REMOTE)
    ctrl.step(inp(throttle=0.5), force=True)
    link.telemetry = tel(state=P.STATE_STOPPING)
    ctrl.step(inp(throttle=0.5), force=True)
    assert ctrl.phase == Phase.MONITOR
    assert last_frame(link).speed_mmps == 0


# ---------------- 退出与急停 ----------------

def test_disarm_sends_disarm_flag_then_idle():
    ctrl, link = make_control()
    link.telemetry = tel()
    ctrl.request_arm(inp())
    link.telemetry = tel(state=P.STATE_REMOTE)
    ctrl.step(inp(), force=True)
    ok, _ = ctrl.request_disarm()
    assert ok and ctrl.phase == Phase.DISARMING
    ctrl.step(inp(), force=True)
    f = last_frame(link)
    assert f.flags & P.FLAG_DISARM_REQ
    assert f.mode == 1 and f.speed_mmps == 0

    link.telemetry = tel(state=P.STATE_IDLE)
    ctrl.step(inp(), force=True)
    assert ctrl.phase == Phase.MONITOR


def test_estop_burst_then_silent_and_latched():
    ctrl, link = make_control()
    link.telemetry = tel()
    now = 500.0
    ctrl.estop(now=now)
    assert ctrl.phase == Phase.ESTOPPED and ctrl.fault_latched
    ctrl.step(inp(), now=now + 0.1, force=True)
    f = last_frame(link)
    assert f.flags & P.FLAG_ESTOP_REQ
    assert f.mode == 0 and f.speed_mmps == 0

    ctrl.step(inp(), now=now + 1.0, force=True)
    f = last_frame(link)
    assert f.flags == 0
    assert ctrl.phase == Phase.ESTOPPED  # 锁存，需人工解除


def test_clear_estop_requires_vehicle_idle():
    ctrl, link = make_control()
    link.telemetry = tel(state=P.STATE_FAULT, fault=1 << 2)
    ctrl.estop()
    ok, why = ctrl.clear_estop()
    assert not ok and "FAULT" in why

    link.telemetry = tel(state=P.STATE_IDLE, fault=0)
    ok, why = ctrl.clear_estop()
    assert ok
    assert ctrl.phase == Phase.MONITOR
    assert not ctrl.fault_latched


def test_clear_estop_rejects_remaining_fault_bits():
    ctrl, link = make_control()
    ctrl.estop()
    link.telemetry = tel(state=P.STATE_IDLE, fault=1)
    ok, why = ctrl.clear_estop()
    assert not ok and "故障位" in why


def test_vehicle_fault_latches_locally():
    ctrl, link = make_control()
    link.telemetry = tel(state=P.STATE_REMOTE)
    ctrl.step(inp(), force=True)
    link.telemetry = tel(state=P.STATE_FAULT, fault=1 << 3)
    ctrl.step(inp(), force=True)
    assert ctrl.fault_latched
    assert ctrl.phase == Phase.MONITOR
    ok, _ = ctrl.request_arm(inp())
    assert not ok


def test_pacing_50hz_when_driving_and_20hz_idle():
    ctrl, link = make_control()
    link.telemetry = tel()
    now = 100.0
    ctrl._next_due = 0.0
    pkt, _ = ctrl.step(inp(), now=now)
    assert pkt is not None
    # 空闲时 20Hz：20ms 内不应再发
    pkt2, _ = ctrl.step(inp(), now=now + 0.01)
    assert pkt2 is None
    pkt3, _ = ctrl.step(inp(), now=now + 0.055)
    assert pkt3 is not None

    ctrl.request_arm(inp(), now=now + 0.06)
    pkt4, _ = ctrl.step(inp(), now=now + 0.07, force=True)
    assert pkt4 is not None
    pkt5, _ = ctrl.step(inp(), now=now + 0.09)
    assert pkt5 is not None  # 行驶/接管中 50Hz

# ---------------- seq：重启后必须严格大于车端 last_seq ----------------

def test_seq_starts_from_wall_clock(tmp_path):
    cfg = load_config(ROOT / "config" / "host.yaml")
    ctrl = ControlLoop(cfg, FakeLink(), seq_file=tmp_path / "seq.json")
    expected = (int(time.time() * 1000) + 1000) & 0xFFFFFFFF
    assert abs(ctrl.seq - expected) < 5000


def test_seq_uses_saved_when_clock_moved_back(tmp_path):
    cfg = load_config(ROOT / "config" / "host.yaml")
    path = tmp_path / "seq.json"
    future = (int(time.time() * 1000) + 60_000) & 0xFFFFFFFF
    path.write_text(json.dumps({"seq": future}), encoding="utf-8")
    ctrl = ControlLoop(cfg, FakeLink(), seq_file=path)
    assert ctrl.seq == (future + 1000) & 0xFFFFFFFF


def test_seq_increases_across_restart(tmp_path):
    cfg = load_config(ROOT / "config" / "host.yaml")
    path = tmp_path / "seq.json"
    first = ControlLoop(cfg, FakeLink(), seq_file=path)
    first.seq = (first.seq + 5000) & 0xFFFFFFFF
    first.save_seq()
    second = ControlLoop(cfg, FakeLink(), seq_file=path)
    assert second.seq > first.seq


def test_seq_saved_file_is_valid_json(tmp_path):
    cfg = load_config(ROOT / "config" / "host.yaml")
    path = tmp_path / "seq.json"
    ctrl = ControlLoop(cfg, FakeLink(), seq_file=path)
    ctrl.seq = 123456
    ctrl.save_seq()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["seq"] == 123456
    assert "saved_at" in data
