"""操作端控制环：请求态状态机 + 安全门控（发送侧的最后一道防线）。

原则（与车端一致）：
1. 先判安全再算控制：遥测/底盘/视频/死守/急停都在生成指令之前判定；
2. 只有车端 `state == REMOTE` 时才允许非零速度/转角，其余一律零；
3. 死守松开、断链、急停都在**下一帧**生效（≤20ms），不等 UI；
4. 急停本地锁存，必须人工解除，且车端不在 FAULT 才允许。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Callable, Optional

from . import protocol as P
from .config import Config
from .model import InputSnapshot, Phase, RingBuffer
from .vehicle_link import VehicleLink


class ControlLoop:
    def __init__(self, cfg: Config, link: VehicleLink,
                 on_event: Optional[Callable[[str, str], None]] = None,
                 seq_file: Optional[Path] = None):
        self.cfg = cfg
        self.link = link
        self.on_event = on_event
        self.seq_file = seq_file or cfg.resolve("logs/seq.json")
        self.phase = Phase.MONITOR
        self.phase_since = time.monotonic()
        self.events: RingBuffer = RingBuffer(400)
        self.block_reason = ""
        self.fault_latched = False
        # 车端要求 seq 严格递增；进程重启后必须 > 车端记住的 last_seq，否则整包被丢。
        # 随机数不保证这一点（实测：预检用 890 万，操作端重启随机到 180 万 → 全丢）。
        # 用「墙上时钟毫秒」为基准，再与本地持久化的上次值取大者。
        base = self._next_seq_base()
        self.seq = base
        self.fseq = base
        self.last_frame: Optional[P.Frame] = None
        self._next_due = 0.0
        self._arm_started = 0.0
        self._disarm_started = 0.0
        self._estop_started = 0.0
        self._neutral_logged = False
        self.tx_times: RingBuffer = RingBuffer(200)
        self.last_tx_at = 0.0
        self.tx_frames = 0
        self.period_ms = 1000.0 / cfg.control.rate_hz
        # 由 app 注入视频健康度，避免 control 依赖视频模块
        self.link_video_age_ms: Optional[float] = None

    # ---- 外部事件 ----
    def request_arm(self, inp: InputSnapshot, now: Optional[float] = None) -> tuple[bool, str]:
        now = now or time.monotonic()
        if self.phase in (Phase.ARMING, Phase.DRIVING):
            return False, "已在接管流程中"
        if self.fault_latched:
            return False, "本地急停已锁存，请先点“解除锁存”"
        ok, reason = self._arm_gate(inp, now)
        if not ok:
            self._log("warn", f"接管被拒绝：{reason}")
            self.block_reason = reason
            return False, reason
        self._enter(Phase.ARMING, now)
        self._arm_started = now
        self._log("info", "申请接管：发送 ARM_REQ|DEADMAN，等待车端进入 REMOTE")
        self._next_due = 0.0
        return True, "申请已发出"

    def request_disarm(self, now: Optional[float] = None) -> tuple[bool, str]:
        now = now or time.monotonic()
        if self.phase not in (Phase.ARMING, Phase.DRIVING):
            return False, "当前不在接管状态"
        self._enter(Phase.DISARMING, now)
        self._disarm_started = now
        self._log("info", "主动退出：发送 DISARM_REQ 1 秒")
        self._next_due = 0.0
        return True, "退出请求已发出"

    def estop(self, now: Optional[float] = None) -> tuple[bool, str]:
        now = now or time.monotonic()
        self._enter(Phase.ESTOPPED, now)
        self._estop_started = now
        self.fault_latched = True
        self._log("error", "软急停：立即发送 ESTOP_REQ（车端将锁存 FAULT）")
        self._next_due = 0.0
        return True, "急停已发出"

    def clear_estop(self) -> tuple[bool, str]:
        tel = self.link.telemetry
        age = self.link.telemetry_age_ms()
        if not tel or age > self.cfg.control.telemetry_timeout_ms:
            return False, "无遥测，无法确认车端状态"
        if tel.state == P.STATE_FAULT:
            return False, "车端仍处于 FAULT，需先在车端执行 /rd/reset 复位"
        if tel.state not in (P.STATE_IDLE,):
            return False, f"车端当前 {tel.state_name}，需先回到 IDLE"
        if tel.fault_bits:
            return False, "车端仍有故障位: " + ",".join(tel.faults)
        if self.phase == Phase.ESTOPPED:
            self._enter(Phase.MONITOR)
        self.fault_latched = False
        self._log("info", "本地急停锁存已解除")
        return True, "已解除"

    # ---- 安全门控 ----
    def _arm_gate(self, inp: InputSnapshot, now: float) -> tuple[bool, str]:
        tel = self.link.telemetry
        if not tel:
            return False, "尚未收到遥测：确认客户端绑定 7001、会话号/密钥与车端一致"
        age = self.link.telemetry_age_ms(now)
        if age > self.cfg.control.telemetry_timeout_ms:
            return False, f"遥测已 {age:.0f}ms 未更新"
        if tel.state == P.STATE_FAULT:
            return False, "车端处于 FAULT，需在车端复位（ros2 service call /rd/reset）"
        if tel.state != P.STATE_IDLE:
            return False, f"车端状态为 {tel.state_name}，只有 IDLE 可接管"
        if tel.can_age_ms > 300:
            return False, f"底盘回读 {tel.can_age_ms}ms > 300ms"
        if tel.fault_bits:
            return False, "车端故障位: " + ",".join(tel.faults)
        if abs(tel.speed_mps) > 0.05:
            return False, f"车辆未静止（{tel.speed_mps:+.2f} m/s）"
        if self.cfg.control.deadman_required and not inp.deadman:
            return False, inp.deadman_reason or "请先挂前进/后退挡（空挡不给油）"
        if self.cfg.control.require_video_for_arm:
            age_v = self.link_video_age_ms
            if age_v is None or age_v > self.cfg.control.video_timeout_ms:
                return False, "视频未就绪（require_video_for_arm=true）"
        return True, ""

    # 由 app 注入视频健康度，避免 control 依赖视频模块（见 __init__）

    # ---- 序号 ----
    def _next_seq_base(self) -> int:
        """重启后必须严格大于车端 last_seq：取「时钟毫秒」与「上次持久化值」的较大者。"""
        base = int(time.time() * 1000) & 0xFFFFFFFF
        try:
            if self.seq_file.exists():
                saved = int(json.loads(self.seq_file.read_text(encoding="utf-8")).get("seq", 0))
                saved &= 0xFFFFFFFF
                ahead = (saved - base) & 0xFFFFFFFF  # 上次值比当前时钟快多少毫秒（时钟回拨）
                # 正常重启时 now > saved，直接用 now；只有时钟回拨才需要沿用上次的值
                if 0 < ahead < 7 * 24 * 3600 * 1000:
                    base = saved
        except (OSError, ValueError, TypeError):
            pass
        return (base + 1000) & 0xFFFFFFFF

    def save_seq(self) -> None:
        try:
            self.seq_file.parent.mkdir(parents=True, exist_ok=True)
            self.seq_file.write_text(
                json.dumps({"seq": self.seq, "saved_at": round(time.time(), 3)}),
                encoding="utf-8")
        except OSError:
            pass

    # ---- 单步 ----
    def step(self, inp: InputSnapshot, now: Optional[float] = None,
             force: bool = False) -> tuple[Optional[bytes], dict]:
        now = now or time.monotonic()
        self._tick_safety(inp, now)
        period = self._period()
        if not force and now < self._next_due:
            return None, self.status(now)
        self._next_due = now + period  # 不补发：落后就重新对齐，避免瞬时爆发
        pkt = self._emit(inp, now)
        return pkt, self.status(now)

    def _period(self) -> float:
        if self.phase in (Phase.ARMING, Phase.DRIVING, Phase.DISARMING):
            return 1.0 / self.cfg.control.rate_hz
        return 1.0 / self.cfg.control.idle_rate_hz

    def _tick_safety(self, inp: InputSnapshot, now: float) -> None:
        tel = self.link.telemetry
        age = self.link.telemetry_age_ms(now)
        timeout = self.cfg.control.telemetry_timeout_ms

        if tel is not None and tel.state == P.STATE_FAULT and not self.fault_latched:
            self.fault_latched = True
            self._log("error", f"车端 FAULT（故障位 {tel.fault_bits:#06x}），已锁定接管")

        if self.phase in (Phase.ARMING, Phase.DRIVING, Phase.DISARMING):
            if age > timeout:
                self._enter(Phase.MONITOR, now)
                self.block_reason = f"遥测超时 {age:.0f}ms，已停止下发"
                self._log("error", self.block_reason)
                return

        if self.phase == Phase.ARMING:
            if tel and tel.state == P.STATE_REMOTE:
                self._enter(Phase.DRIVING, now)
                self.block_reason = ""
                self._log("info", "车端已 REMOTE：接管生效")
                return
            if tel and tel.state == P.STATE_FAULT:
                self._enter(Phase.MONITOR, now)
                self.block_reason = "车端 FAULT，接管中止"
                self._log("error", self.block_reason)
                return
            if now - self._arm_started > self.cfg.control.arm_timeout_ms / 1000.0:
                self._enter(Phase.MONITOR, now)
                self.block_reason = self._arm_failure_reason(tel, age)
                self._log("warn", "接管超时：" + self.block_reason)
            return

        if self.phase == Phase.DRIVING:
            # 接管后不回空挡自动退出：空挡只把速度置零，车端保持 REMOTE，
            # 直到操作员显式“退出接管”（或急停 / 断链 / 车端离开 REMOTE）。
            if not inp.deadman and not self._neutral_logged:
                self._neutral_logged = True
                self._log("info", "空挡：零速保持 REMOTE（点“退出接管”才结束）")
            elif inp.deadman:
                self._neutral_logged = False
            if tel and tel.state not in (P.STATE_REMOTE, P.STATE_ARMED):
                self._enter(Phase.MONITOR, now)
                self.block_reason = f"车端离开 REMOTE（{tel.state_name}），本地停止下发"
                self._log("warn", self.block_reason)
            return

        if self.phase == Phase.DISARMING:
            if tel and tel.state == P.STATE_IDLE:
                self._enter(Phase.MONITOR, now)
                self._log("info", "车端已 IDLE，退出完成")
                return
            if now - self._disarm_started > (self.cfg.control.disarm_hold_ms + 1500) / 1000.0:
                self._enter(Phase.MONITOR, now)
                self.block_reason = "退出超时，已停止下发（请检查车端状态）"
                self._log("warn", self.block_reason)
            return

        if self.phase == Phase.ESTOPPED:
            # 急停冲击发送结束后保持锁存，只发静默心跳，不再干扰车端复位
            return

    def _arm_failure_reason(self, tel: Optional[P.Telemetry], age: float) -> str:
        if tel is None:
            return "未收到遥测"
        if age > self.cfg.control.telemetry_timeout_ms:
            return f"遥测停滞 {age:.0f}ms"
        if tel.state == P.STATE_IDLE:
            return (f"车端仍为 IDLE：检查挡位是否在前进/后退、DEADMAN 是否持续、"
                    f"can_age={tel.can_age_ms}ms、fault=0x{tel.fault_bits:04x}")
        return f"车端停在 {tel.state_name}"

    # ---- 组帧 ----
    def _emit(self, inp: InputSnapshot, now: float) -> bytes:
        flags = 0
        mode = 0
        speed = 0
        steer = 0
        c = self.cfg.control

        if self.phase == Phase.ARMING:
            flags = P.FLAG_ARM_REQ | P.FLAG_DEADMAN
            mode = 1
        elif self.phase == Phase.DRIVING:
            flags = P.FLAG_ARM_REQ | P.FLAG_DEADMAN
            mode = 1
            if inp.brake > c.brake_threshold:
                flags |= P.FLAG_BRAKE
            if inp.reverse:
                flags |= P.FLAG_REVERSE
            steer = int(round(max(-1.0, min(1.0, inp.steer_norm)) * c.max_steer_deg * 100))
            if not inp.deadman:
                speed = 0          # 空挡：车端保持 REMOTE，但速度必须为 0
            elif inp.brake > c.brake_threshold:
                speed = 0
            else:
                v = inp.throttle * c.max_speed_mps
                if inp.reverse:
                    v = -min(v, c.max_reverse_mps)
                speed = int(round(v * 1000))
        elif self.phase == Phase.DISARMING:
            flags = P.FLAG_DISARM_REQ | P.FLAG_DEADMAN
            mode = 1
        elif self.phase == Phase.ESTOPPED:
            if now - self._estop_started <= c.estop_burst_ms / 1000.0:
                flags = P.FLAG_ESTOP_REQ
            mode = 0
        # MONITOR: 全零

        self.seq = (self.seq + 1) & 0xFFFFFFFF
        self.fseq = (self.fseq + 1) & 0xFFFFFFFF
        frame = P.Frame(self.fseq, P.mono_ms(), steer, speed, flags, mode)
        packet = P.build_control(self.link.key, self.cfg.vehicle.session_id,
                                 self.seq, frame, self.last_frame)
        self.last_frame = frame

        if self.link.send_control(packet):
            self.tx_times.push(now)
            self.last_tx_at = now
            self.tx_frames += 1
        return packet

    # ---- 状态输出 ----
    def _enter(self, phase: Phase, now: Optional[float] = None) -> None:
        if phase == self.phase:
            return
        old = self.phase
        if phase != Phase.DRIVING:
            self._neutral_logged = False
        self.phase = phase
        self.phase_since = now or time.monotonic()
        self._log("info", f"阶段 {old.value} → {phase.value}")
        self._next_due = 0.0

    def _log(self, level: str, text: str) -> None:
        item = {"t": round(time.time(), 3), "level": level, "text": text}
        self.events.push(item)
        if self.on_event:
            self.on_event(level, text)

    def tx_hz(self) -> float:
        ts = self.tx_times.items[-50:]
        if len(ts) < 2:
            return 0.0
        span = ts[-1] - ts[0]
        return (len(ts) - 1) / span if span > 0 else 0.0

    def jitter_ms(self) -> dict:
        ts = self.tx_times.items[-50:]
        if len(ts) < 3:
            return {"p50": 0.0, "p99": 0.0, "max": 0.0}
        gaps = sorted((b - a) * 1000.0 for a, b in zip(ts, ts[1:]))
        def q(p: float) -> float:
            i = min(len(gaps) - 1, max(0, int(round(p * (len(gaps) - 1)))))
            return round(gaps[i], 2)
        return {"p50": q(0.5), "p99": q(0.99), "max": round(gaps[-1], 2)}

    def status(self, now: Optional[float] = None) -> dict:
        now = now or time.monotonic()
        f = self.last_frame
        return {
            "phase": self.phase.value,
            "phase_ms": round((now - self.phase_since) * 1000, 0),
            "flags": f.flags if f else 0,
            "flags_text": P.flags_text(f.flags) if f else "0",
            "mode": f.mode if f else 0,
            "steer_cdeg": f.steer_cdeg if f else 0,
            "speed_mmps": f.speed_mmps if f else 0,
            "seq": self.seq,
            "fseq": self.fseq,
            "tx_hz": round(self.tx_hz(), 1),
            "jitter": self.jitter_ms(),
            "block_reason": self.block_reason,
            "fault_latched": self.fault_latched,
            "sending": self.last_tx_at > 0,
        }
