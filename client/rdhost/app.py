"""操作端主程序：装配 UDP 链路、控制环、G29、视频代理与本地 UI 网关。"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import logging
import logging.handlers
import os
import sys
import time
import webbrowser
from collections import deque
from pathlib import Path
from typing import Optional

from . import __version__
from . import protocol as P
from .calibration import CalibrationWizard
from .config import Config, ConfigError, load_config
from .control import ControlLoop
from .gamepad import Calibration, GamepadReader
from .hub import ClientConn, Hub
from .input import InputManager
from .lidar import LidarProxy
from .model import InputSnapshot, Phase, RingBuffer
from .shifter import ShifterMap, ShifterWizard
from .vehicle_link import VehicleLink
from .video import VideoProxy

log = logging.getLogger("rdhost")

BANNER = r"""
+--------------------------------------------------------------+
|          远程驾驶 · 操作端客户端（Windows）                  |
+--------------------------------------------------------------+
"""


def _setup_console() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    if os.name == "nt":
        try:
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)  # type: ignore[attr-defined]
        except Exception:
            pass


class HostApp:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.key = P.parse_key(cfg.vehicle.session_key)
        self.started_at = time.time()
        self.running = False
        self.events: RingBuffer = RingBuffer(300)
        self.last_input = InputSnapshot()
        self._tasks: list[asyncio.Task] = []
        self._recorder = None
        self._last_pad_connected: Optional[bool] = None
        self._warn_codes: set[str] = set()
        self._loss_hist: deque[tuple[float, int, int]] = deque(maxlen=400)
        self._probe_seq = 0
        self._last_link_restart = 0.0
        self._timer_period = False

        self.reader: Optional[GamepadReader] = None
        self.calibration_error = ""
        self.using_default_mapping = False
        if cfg.input.gamepad.enabled:
            cal, err = Calibration.load(cfg.calibration_path)
            if cal is None and cfg.input.gamepad.use_defaults_when_uncalibrated:
                cal = Calibration.defaults()
                self.using_default_mapping = True
                err = ""
            self.calibration_error = err
            self.reader = GamepadReader(cfg.input.gamepad.poll_hz, cal)
        self.shifter_file = cfg.resolve(cfg.input.gamepad.shifter_file)
        self.shifter = ShifterMap.load(self.shifter_file) if cfg.input.gamepad.enabled else None
        self.shifter_wizard = ShifterWizard(self.shifter_file) if cfg.input.gamepad.enabled else None
        self.inputs = InputManager(cfg, self.reader, self.shifter)
        self.link = VehicleLink(cfg, self.key)
        self.control = ControlLoop(cfg, self.link)
        self.video = VideoProxy(cfg, self._on_vehicle_hello, self._on_video_frame,
                                self._on_video_state)
        self.lidar = LidarProxy(cfg, self._on_lidar_hello, self._on_lidar_frame,
                                self._on_lidar_state)
        self.wizard = CalibrationWizard(self.reader, cfg.calibration_path) if self.reader else None
        web_dir = cfg.root / "web"
        self.hub = Hub(cfg, web_dir, self._on_ui_command)
        self.control.on_event = self._on_control_event
        self.control.link_video_age_ms = None

    # ================= 日志 =================
    def setup_logging(self) -> None:
        log_dir = self.cfg.resolve(self.cfg.logging.dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        level = getattr(logging, str(self.cfg.logging.level).upper(), logging.INFO)
        root = logging.getLogger()
        root.setLevel(level)
        for h in list(root.handlers):
            root.removeHandler(h)
        fmt = logging.Formatter("%(asctime)s %(levelname)-5s %(name)s | %(message)s",
                                datefmt="%H:%M:%S")
        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(fmt)
        root.addHandler(ch)
        fh = logging.handlers.RotatingFileHandler(
            log_dir / self.cfg.logging.file, maxBytes=4 << 20, backupCount=5, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
        logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

    def _timer_resolution(self, enable: bool) -> None:
        """Windows 默认定时器 15.6ms，会把 50Hz 打成 31ms；提到 1ms。"""
        if os.name != "nt":
            return
        try:
            winmm = ctypes.WinDLL("winmm")  # type: ignore[attr-defined]
            if enable:
                winmm.timeBeginPeriod(1)
                self._timer_period = True
            elif self._timer_period:
                winmm.timeEndPeriod(1)
                self._timer_period = False
        except Exception as e:
            log.warning("设置定时器精度失败: %s", e)

    # ================= 事件 =================
    def _log_event(self, level: str, text: str) -> None:
        self.events.push({"t": round(time.time(), 3), "level": level, "text": text})
        if level == "error":
            log.error(text)
        elif level == "warn":
            log.warning(text)
        else:
            log.info(text)
        self.hub.broadcast_event({"type": "event", "t": round(time.time(), 3),
                                  "level": level, "text": text})

    def _on_control_event(self, level: str, text: str) -> None:
        self._log_event(level, text)

    def _on_vehicle_hello(self, sid: int, hello: dict) -> None:
        self.hub.broadcast_video_hello(sid, hello)
        label = {0: "前视", 1: "后视", 2: "左视", 3: "右视"}.get(sid, str(sid))
        self._log_event("info", f"{label}视频已就绪 {hello.get('width')}x{hello.get('height')}@"
                                 f"{hello.get('fps')} {hello.get('codec')}")

    def _on_video_frame(self, sid: int, data: bytes) -> None:
        self.hub.broadcast_video(data)

    def _on_video_state(self, sid: int) -> None:
        stream = self.video.streams.get(sid)
        label = {0: "前视", 1: "后视", 2: "左视", 3: "右视"}.get(sid, str(sid))
        if stream is not None and stream.connected:
            self._log_event("info", f"{label}视频通道已连接")
        else:
            self._log_event("warn", f"{label}视频通道断开: "
                                     f"{(stream.error if stream else '') or '连接关闭'}")

    def _on_lidar_hello(self, hello: dict) -> None:
        self.hub.broadcast_lidar_hello(hello)
        self._log_event("info", f"雷达已就绪 {hello.get('range_m')}m · "
                                 f"{hello.get('points', 0)} 点")

    def _on_lidar_frame(self, data: bytes) -> None:
        self.hub.broadcast_lidar(data)

    def _on_lidar_state(self, connected: bool) -> None:
        if not self.lidar.enabled:
            return
        if connected:
            self._log_event("info", "雷达通道已连接")
        else:
            self._log_event("warn", f"雷达通道断开: {self.lidar.error or '连接关闭'}")

    # ================= UI 指令 =================
    async def _on_ui_command(self, conn: ClientConn, cmd: dict) -> None:
        name = str(cmd.get("cmd", ""))
        ok, msg = True, ""

        if name == "arm":
            ok, msg = self.control.request_arm(self.last_input)
            if ok:
                self.control.step(self.last_input, force=True)
        elif name == "disarm":
            ok, msg = self.control.request_disarm()
            if ok:
                self.control.step(self.last_input, force=True)
        elif name == "estop":
            ok, msg = self.control.estop()
            self.control.step(self.last_input, force=True)
            self._log_event("error", "操作员触发软急停")
        elif name == "clear_estop":
            ok, msg = self.control.clear_estop()
        elif name == "gear":
            try:
                gear = self.inputs.set_gear(str(cmd.get("value", "neutral")))
            except ValueError as e:
                ok, msg = False, str(e)
            else:
                tel = self.link.telemetry
                speed = tel.speed_mps if tel else 0.0
                if gear.value == "reverse" and speed > 0.15:
                    self.inputs.set_gear("neutral")
                    ok, msg = False, "车辆未静止，禁止挂倒挡"
                elif gear.value == "forward" and speed < -0.15:
                    self.inputs.set_gear("neutral")
                    ok, msg = False, "车辆正在后退，请停稳后再挂前进挡"
                else:
                    self._log_event("info", f"挡位切换：{gear.label}")
                    msg = f"挡位：{gear.label}"
        elif name == "deadman":
            ok, msg = False, "已改为挡位控制（空挡/前进/后退），不再需要死守键"
        elif name == "focus":
            focused = bool(cmd.get("focused", True))
            self.inputs.set_focus(focused)
            if not focused:
                msg = "页面失焦：键盘量已释放"
        elif name == "key":
            self.inputs.set_key(str(cmd.get("key", "")), bool(cmd.get("down", False)))
        elif name == "source":
            value = str(cmd.get("value", "auto"))
            if value not in ("auto", "gamepad", "keyboard"):
                ok, msg = False, "输入源必须是 auto/gamepad/keyboard"
            else:
                self.cfg.input.source = value
                self.inputs.reset_motion()
                self._log_event("info", f"输入源切换为 {value}")
        elif name == "idr":
            sid = cmd.get("stream")
            try:
                sid = None if sid is None else int(sid)
            except (TypeError, ValueError):
                sid = None
            ok = await self.video.request_idr(sid)
            msg = "已请求关键帧" if ok else "视频未连接"
        elif name == "calibrate":
            if self.wizard is None:
                ok, msg = False, "手柄未启用"
            else:
                ok, msg = self._calibrate_action(cmd)
        elif name == "shifter_learn":
            ok, msg = self._shifter_action(cmd)
        elif name == "ping":
            msg = "pong"
        else:
            ok, msg = False, f"未知指令: {name}"

        conn.send_json({"type": "reply", "cmd": name, "ok": ok, "text": msg})

    def _calibrate_action(self, cmd: dict) -> tuple[bool, str]:
        assert self.wizard is not None
        action = str(cmd.get("action", ""))
        if action == "start":
            self.wizard.start()
            self._log_event("info", "开始 G29 标定")
            return True, "标定开始"
        if action == "cancel":
            self.wizard.cancel()
            return True, "已取消"
        if action == "next":
            done = self.wizard.advance(skip=False)
            if self.wizard.error:
                return False, self.wizard.error
            if done:
                self._log_event("info", "G29 标定完成并保存")
                return True, "标定完成"
            return True, "已记录"
        if action == "skip":
            self.wizard.advance(skip=True)
            if self.wizard.error:
                return False, self.wizard.error
            return True, "已跳过"
        if action == "auto":
            self.wizard.set_auto(bool(cmd.get("value", True)))
            return True, "已切换"
        return False, f"未知标定动作: {action}"

    def _shifter_action(self, cmd: dict) -> tuple[bool, str]:
        wiz = self.shifter_wizard
        if wiz is None:
            return False, "手柄未启用"
        action = str(cmd.get("action", ""))
        if action == "start":
            wiz.start()
            self._log_event("info", "开始排挡杆学习：请依次挂 前进、倒挡、空挡")
            return True, "请把挡杆挂到「前进」挡（任意前进挡）后点下一步"
        if action == "cancel":
            wiz.cancel()
            return True, "已取消"
        if action == "next":
            done = wiz.advance()
            if wiz.error:
                return False, wiz.error
            if done:
                self.shifter = ShifterMap.load(self.shifter_file)
                self.inputs.shifter = self.shifter
                self._log_event("info", "排挡杆学习完成并保存")
                return True, "排挡杆学习完成"
            title = wiz.as_dict().get("title", "")
            return True, f"已记录，下一步：挂「{title}」"
        return False, f"未知排挡动作: {action}"

    # ================= 状态组装 =================
    def _warnings(self, age: float, vid: dict) -> list[dict]:
        w: list[dict] = []

        def add(level: str, text: str, code: str) -> None:
            w.append({"level": level, "text": text, "code": code})

        tel = self.link.telemetry
        if self.link.bind_error:
            add("error", self.link.bind_error, "BIND")
        if tel is None:
            add("warn", f"等待遥测（客户端须绑定 {self.cfg.vehicle.telemetry_port} 端口，"
                        f"会话号/密钥与车端一致）", "NO_TELEMETRY")
        elif age > self.cfg.control.telemetry_timeout_ms:
            add("error", f"遥测中断 {age:.0f}ms（>{self.cfg.control.telemetry_timeout_ms}ms）",
                "TELEMETRY_LOST")
        if tel is not None:
            if tel.can_age_ms > 300:
                add("error", f"底盘回读超时 {tel.can_age_ms}ms", "CAN_TIMEOUT")
            for name in tel.faults:
                lvl = "error" if name in ("CAN_TIMEOUT", "ESTOP_HW", "ESTOP_SW", "CHASSIS_FAULT") else "warn"
                add(lvl, f"车端故障: {P.FAULT_TEXT.get(name, name)}", f"FAULT_{name}")
            if tel.battery < 10:
                add("error", f"电量 {tel.battery}%，必须返航", "BATTERY")
            elif tel.battery < 20:
                add("warn", f"电量 {tel.battery}%，建议限速", "BATTERY")
            if tel.state == P.STATE_FAULT:
                add("error", "车端 FAULT：需在车端执行 /rd/reset 复位", "VEHICLE_FAULT")
        if self.cfg.video.enabled:
            if not vid.get("connected"):
                lost = "、".join(vid.get("lost") or []) or "车端 8443-8446"
                add("warn", f"视频未连接：{lost}", "VIDEO_DOWN")
            elif vid.get("age_ms") is not None and vid["age_ms"] > self.cfg.control.video_timeout_ms:
                add("error", f"视频中断 {vid['age_ms']:.0f}ms", "VIDEO_LOST")
        lid = self.lidar.as_dict()
        if lid["enabled"]:
            if not lid["connected"]:
                add("warn", f"雷达未连接：{lid['url']}", "LIDAR_DOWN")
            elif lid["age_ms"] is not None and lid["age_ms"] > 1500:
                add("warn", f"雷达中断 {lid['age_ms']:.0f}ms", "LIDAR_LOST")
            elif lid["age_ms"] is None and (lid.get("connected_s") or 0) > 5:
                add("warn", "雷达已连接但无点云：检查雷达网口 LINK / rslidar_sdk 驱动",
                    "LIDAR_EMPTY")
        if self.link.rtt_ms > 300:
            add("error", f"RTT {self.link.rtt_ms:.0f}ms > 300ms，立即停车", "RTT")
        elif self.link.rtt_ms > 200:
            add("warn", f"RTT {self.link.rtt_ms:.0f}ms 偏高，建议减速", "RTT")
        # 车端 loss_permille 已知缺陷：首包 expected=seq+1，客户端用大序号起步时恒为 999‰
        if tel is not None and tel.loss_permille >= 900 and self.link.probes_sent >= 20:
            ack_permille = 1000 - self.link.as_dict()["probe_loss_permille"]
            if ack_permille >= 950:
                add("warn", f"车端丢包率 {tel.loss_permille}‰ 不可信（探针应答 {ack_permille/10:.1f}%）；"
                            f"车端首包 seq 统计缺陷，以探针为准", "LOSS_BOGUS")
        if self.control.phase == Phase.ESTOPPED:
            add("error", "本地急停锁存：确认车已停稳，车端复位后点“解除锁存”", "ESTOP")
        if self.link.auth_fail:
            add("error", f"鉴权失败 {self.link.auth_fail} 次：密钥/会话号不一致", "AUTH")
        # 车端 CTRL_LOST 一直不消：本端在发但车端没收下（典型是 seq 回退/白名单/端口不对）
        if (tel is not None and (tel.fault_bits & (1 << 4))
                and self.link.tx_packets > 50 and self.link.tx_errors == 0
                and self.link.telemetry_age_ms() < 1000):
            add("error", "车端持续报 CTRL_LOST：控制包未被接受（seq 回退/白名单/端口），检查车端日志 seq_drop",
                "CTRL_NOT_ACCEPTED")
        if self.control.block_reason:
            add("warn", f"接管受阻: {self.control.block_reason}", "ARM_BLOCK")
        if self.cfg.input.gamepad.enabled:
            pad = self.reader.snapshot() if self.reader else None
            if pad and not pad.connected:
                add("warn", "未检测到 G29（可继续用键盘，或检查 USB/G HUB）", "GAMEPAD")
            elif pad and pad.connected and self.reader and self.reader.calibration is None:
                add("warn", "G29 未标定：先完成标定向导，否则只能用键盘", "CALIB")
            elif pad and pad.connected and self.shifter is None:
                add("info", "排挡杆未学习：可用挡位按钮 / 键盘 1-2-3；点「排挡杆学习」可启用挡杆", "SHIFTER")
        if self.wizard and self.wizard.active:
            add("info", "标定向导进行中，车辆不应行驶", "CALIB_ACTIVE")
        if not self.inputs.ui_focused:
            add("warn", "页面失焦：键盘量已释放", "FOCUS")
        if self.cfg.vehicle.session_key == P.DEFAULT_KEY_TEXT:
            add("warn", "会话密钥仍为默认值，上线前必须更换", "DEFAULT_KEY")
        if self.link.tx_errors and (tel is None or age > 1000):
            add("warn", f"UDP 发送错误 {self.link.tx_errors} 次（对端不可达？）", "TX")
        return w

    def _control_loss_window(self, now: float, tel: Optional[P.Telemetry]) -> Optional[int]:
        """用“累计丢包率 + 本端已发控制帧数”反推最近 5 秒控制丢包。

        车端 loss_permille = lost/expected*1000，expected 与本端 tx_frames 同步增长；
        因此 5 秒窗口内 lost = p1*x1 - p0*x0，窗口丢包率 = lost/(x1-x0)。
        """
        if tel is None:
            return None
        if tel.loss_win_permille is not None:
            return int(tel.loss_win_permille)
        x = int(self.control.tx_frames)
        p = int(tel.loss_permille)
        if self._loss_hist:
            _, _p_last, x_last = self._loss_hist[-1]
            # 只在本端发送计数回退（客户端重启）时清空；累计丢包率会随新包正常下降，不能清。
            if x < x_last:
                self._loss_hist.clear()
        self._loss_hist.append((now, p, x))
        cutoff = now - 5.0
        while len(self._loss_hist) > 2 and self._loss_hist[0][0] < cutoff:
            self._loss_hist.popleft()
        if len(self._loss_hist) < 2:
            return p
        _, p0, x0 = self._loss_hist[0]
        _, p1, x1 = self._loss_hist[-1]
        dx = x1 - x0
        if dx < 5:
            return p
        lost = (p1 * x1 - p0 * x0) / 1000.0
        if lost < 0:
            return 0
        return int(max(0, min(1000, round(lost * 1000.0 / dx))))

    def build_status(self) -> dict:
        now = time.monotonic()
        age = self.link.telemetry_age_ms(now)
        vid = self.video.as_dict()
        ctrl = self.control.status(now)
        inp = self.last_input
        tel = self.link.telemetry
        pad = self.reader.snapshot() if self.reader else None
        warnings = self._warnings(age, vid)
        link = self.link.as_dict()
        link["loss_win_permille"] = self._control_loss_window(now, tel)
        link["loss_cumulative_permille"] = None if tel is None else int(tel.loss_permille)

        # 告警集合变化时打日志，避免刷屏
        codes = {x["code"] for x in warnings if x["level"] in ("warn", "error")}
        for c in codes - self._warn_codes:
            log.debug("告警新增: %s", c)
        self._warn_codes = codes

        return {
            "type": "status",
            "t": round(time.time(), 3),
            "server": {
                "version": __version__,
                "config": str(self.cfg.path),
                "ui": f"http://{self.cfg.ui.bind}:{self.cfg.ui.port}/",
                "uptime_s": round(time.time() - self.started_at, 0),
                "clients": len(self.hub.clients),
            },
            "target": {
                "host": self.cfg.vehicle.host,
                "control_port": self.cfg.vehicle.control_port,
                "telemetry_port": self.cfg.vehicle.telemetry_port,
                "video_url": self.cfg.vehicle.video_url,
                "video_urls": self.cfg.vehicle.video_urls,
                "lidar_url": self.cfg.vehicle.lidar_url,
                "session_id": self.cfg.vehicle.session_id,
            },
            "link": link,
            "vehicle": None if tel is None else {
                "state": tel.state,
                "state_name": tel.state_name,
                "speed_mmps": tel.speed_mmps,
                "speed_mps": round(tel.speed_mps, 3),
                "steer_cdeg": tel.steer_cdeg,
                "steer_deg": round(tel.steer_deg, 2),
                "battery": tel.battery,
                "fault_bits": tel.fault_bits,
                "faults": tel.faults,
                "fault_texts": tel.fault_texts,
                "can_age_ms": tel.can_age_ms,
                "loss_permille": tel.loss_permille,
                "fps": tel.fps,
                "cpu_pct": tel.cpu_pct,
                "latched": tel.latched_fault,
            },
            "local": {
                **ctrl,
                "gear": inp.gear.value,
                "gear_label": inp.gear_label,
                "shifter_mapped": self.shifter is not None,
                "shifter": self.shifter_wizard.as_dict() if self.shifter_wizard else None,
                "deadman": inp.deadman,
                "deadman_reason": inp.deadman_reason,
                "source": inp.source.value,
                "calibrated": inp.calibrated,
                "steer_norm": round(inp.steer_norm, 3),
                "wheel_deg": round(inp.wheel_deg, 1),
                "throttle": round(inp.throttle, 3),
                "brake": round(inp.brake, 3),
                "reverse": inp.reverse,
                "focused": self.inputs.ui_focused,
                "config_source": self.cfg.input.source,
                "max_speed_mps": self.cfg.control.max_speed_mps,
                "max_steer_deg": self.cfg.control.max_steer_deg,
                "wheel_range_deg": self.cfg.control.wheel_range_deg,
                "calib": self.wizard.as_dict() if self.wizard else None,
                "gamepad": None if pad is None else {
                    "connected": pad.connected,
                    "name": pad.name,
                    "guid": pad.guid,
                    "axes": [round(a, 3) for a in pad.axes],
                    "buttons": list(pad.buttons),
                    "hat": list(pad.hat),
                    "error": pad.error,
                },
            },
            "video": vid,
            "lidar": self.lidar.as_dict(),
            "warnings": warnings,
        }

    # ================= 周期任务 =================
    async def _control_loop(self) -> None:
        loop = asyncio.get_running_loop()
        next_t = loop.time()
        while self.running:
            now = time.monotonic()
            inp = self.inputs.snapshot(now)
            self.last_input = inp
            self.control.link_video_age_ms = self.video.age_ms()
            # 由本循环统一控制节拍（force=True），避免与 ControlLoop 内部节拍互相“打架”
            self.control.step(inp, now, force=True)
            period = self.control._period()
            next_t += period
            if next_t < loop.time() - 0.005:
                next_t = loop.time()  # 落后 >5ms 重新对齐，不补发
            await self._sleep_until(next_t)

    async def _sleep_until(self, deadline: float) -> None:
        """高精度等待：先 sleep，最后 1.5ms 自旋。

        Windows 默认定时器粒度 15.6ms，纯 asyncio.sleep(20ms) 会打成 16/32ms 交替，
        实测只有 ~29Hz。自旋 1.5ms 后 50Hz 抖动可压到 1ms 内（代价 ~7% 单核）。
        """
        loop = asyncio.get_running_loop()
        while True:
            delay = deadline - loop.time()
            if delay <= 0:
                return
            if delay > 0.0015:
                await asyncio.sleep(delay - 0.0015)
            else:
                while loop.time() < deadline:
                    pass
                return

    async def _probe_loop(self) -> None:
        period = 1.0 / self.cfg.control.probe_hz
        while self.running:
            self.link.send_probe(self.control.seq, P.mono_ms())
            await asyncio.sleep(period)

    async def _status_loop(self) -> None:
        period = 1.0 / self.cfg.ui.status_hz
        loop = asyncio.get_running_loop()
        next_t = loop.time()
        while self.running:
            pad = self.reader.snapshot() if self.reader else None
            if pad is not None and self.wizard is not None:
                self.wizard.tick(pad)
                if self.shifter_wizard is not None:
                    self.shifter_wizard.tick(pad)
                if pad.connected != self._last_pad_connected:
                    self._last_pad_connected = pad.connected
                    self._log_event("info" if pad.connected else "warn",
                                    f"G29 {'已连接: ' + pad.name if pad.connected else '已断开'}")
            self.hub.broadcast_status(self.build_status())
            next_t += period
            await asyncio.sleep(max(0.0, next_t - loop.time()))

    async def _flight_recorder(self) -> None:
        if not self.cfg.logging.flight_recorder:
            return
        log_dir = self.cfg.resolve(self.cfg.logging.dir)
        path = log_dir / f"flight-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
        self._recorder = path.open("a", encoding="utf-8")
        try:
            while self.running:
                tel = self.link.telemetry
                rec = {
                    "t": round(time.time(), 3),
                    "phase": self.control.phase.value,
                    "v_state": None if tel is None else tel.state,
                    "v_speed": None if tel is None else tel.speed_mmps,
                    "v_steer": None if tel is None else tel.steer_cdeg,
                    "cmd_speed": self.control.last_frame.speed_mmps if self.control.last_frame else 0,
                    "cmd_steer": self.control.last_frame.steer_cdeg if self.control.last_frame else 0,
                    "flags": self.control.last_frame.flags if self.control.last_frame else 0,
                    "deadman": self.last_input.deadman,
                    "rtt": round(self.link.rtt_ms, 1),
                    "tel_age": None if not self.link.telemetry_at else round(self.link.telemetry_age_ms(), 0),
                    "video_age": self.video.age_ms(),
                    "battery": None if tel is None else tel.battery,
                    "faults": 0 if tel is None else tel.fault_bits,
                }
                self._recorder.write(json.dumps(rec, ensure_ascii=False) + "\n")
                await asyncio.sleep(0.1)
        finally:
            if self._recorder:
                self._recorder.close()
                self._recorder = None

    async def _link_watchdog(self) -> None:
        """对端重启/异常后 UDP 静默时重建接收套接字（Windows ICMP 副作用的自愈）。"""
        while self.running:
            await asyncio.sleep(2.0)
            now = time.monotonic()
            if (self.link.tx_packets > 50 and self.link.last_rx_at > 0
                    and now - self.link.last_rx_at > 8.0
                    and now - self._last_link_restart > 30.0):
                self._last_link_restart = now
                self._log_event("warn", "UDP 已 8 秒无回包，重建接收套接字")
                try:
                    await self.link.restart()
                except OSError as e:
                    self._log_event("error", f"重建 UDP 套接字失败: {e}")

    async def _housekeeping(self) -> None:
        while self.running:
            await asyncio.sleep(10.0)
            self.control.save_seq()  # 记住序号，保证重启后不被车端当作回退丢弃
            tel = self.link.telemetry
            log.info("链路 ok=%d/%d auth_fail=%d tx_err=%d rtt=%.1fms tel_age=%.0fms "
                     "state=%s phase=%s video=%s",
                     self.link.rx_packets, self.link.tx_packets, self.link.auth_fail,
                     self.link.tx_errors, self.link.rtt_ms, self.link.telemetry_age_ms(),
                     tel.state_name if tel else "N/A", self.control.phase.value,
                     self.video.as_dict()["connected"])

    # ================= 启动/停止 =================
    def _print_banner(self) -> None:
        c = self.cfg
        print(BANNER)
        print(f"  车端控制 : {c.vehicle.host}:{c.vehicle.control_port} (UDP)")
        print(f"  车端遥测 : {c.vehicle.host}:{c.vehicle.telemetry_port} (UDP, 本机绑定)")
        print(f"  车端视频 : {c.vehicle.video_url}")
        print(f"  车端雷达 : {c.vehicle.lidar_url or '未启用'}")
        print(f"  本地 UI  : http://{c.ui.bind}:{c.ui.port}/")
        print(f"  配置文件 : {c.path}")
        print(f"  会话号   : {c.vehicle.session_id}   密钥: {'*' * 8}{c.vehicle.session_key[-4:]}")
        print(f"  限速/限角: {c.control.max_speed_mps} m/s / {c.control.max_steer_deg}°")
        print()
        for name, ok, detail in P.selftest(c.vehicle.session_key):
            print(f"  协议自检 {name}: {'PASS' if ok else 'FAIL ' + detail}")
        print()

    async def run(self) -> None:
        self.running = True
        self._timer_resolution(True)
        self._print_banner()
        for problem in self.cfg.check():
            self._log_event("warn" if problem.startswith("WARN") else "error", problem)

        if self.reader:
            self.reader.start()
            pad = self.reader.snapshot()
            if pad.connected:
                cal = self.reader.calibration
                self._log_event("info", f"G29 已连接: {pad.name}（{len(pad.axes)} 轴 / "
                                         f"{len(pad.buttons)} 键）")
                if cal:
                    if self.using_default_mapping:
                        self._log_event("info", "使用 G29 内置默认映射（无需标定）：A0 方向 / A2 油门 / A3 刹车，"
                                                 "A1 为离合；挡位控制 空挡/前进/后退")
                    else:
                        self._log_event("info", f"已加载标定: wheel axis={cal.wheel.axis}, "
                                                 f"throttle={cal.throttle.axis}, brake={cal.brake.axis}")
                else:
                    self._log_event("warn", f"G29 未标定（{self.calibration_error}），"
                                             f"请打开 UI 完成标定向导")
            else:
                self._log_event("warn", "启动时未检测到 G29")

        try:
            await self.link.start()
        except OSError as e:
            self._log_event("error", str(e))
            self._timer_resolution(False)
            raise SystemExit(2)

        self.video.start()
        self.lidar.start()
        await self.hub.start()
        self.hub.latest_host_hello = {
            "type": "hello_host",
            "version": __version__,
            "title": self.cfg.ui.title,
            "target": {"host": self.cfg.vehicle.host,
                       "control_port": self.cfg.vehicle.control_port,
                       "telemetry_port": self.cfg.vehicle.telemetry_port,
                       "video_url": self.cfg.vehicle.video_url,
                       "video_urls": self.cfg.vehicle.video_urls,
                       "lidar_url": self.cfg.vehicle.lidar_url},
        }
        self._log_event("info", f"操作端已启动 {__version__}，目标 {self.cfg.vehicle.host}")

        if self.cfg.ui.open_browser:
            webbrowser.open(f"http://{self.cfg.ui.bind}:{self.cfg.ui.port}/")

        self._tasks = [
            asyncio.create_task(self._control_loop(), name="control"),
            asyncio.create_task(self._probe_loop(), name="probe"),
            asyncio.create_task(self._status_loop(), name="status"),
            asyncio.create_task(self._flight_recorder(), name="recorder"),
            asyncio.create_task(self._link_watchdog(), name="link-watchdog"),
            asyncio.create_task(self._housekeeping(), name="housekeeping"),
        ]
        try:
            await asyncio.gather(*self._tasks)
        except asyncio.CancelledError:
            pass
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        if not self.running:
            return
        self.running = False
        self._log_event("info", "正在停止操作端…")
        if self.control.phase in (Phase.ARMING, Phase.DRIVING):
            self.control.request_disarm()
            deadline = time.monotonic() + 0.6
            while time.monotonic() < deadline:
                self.control.step(self.last_input, force=True)
                await asyncio.sleep(0.02)
        # 收尾：连发几帧零速，确保车端看到"零指令"
        for _ in range(5):
            self.control.step(self.last_input, force=True)
            await asyncio.sleep(0.02)
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        await self.video.stop()
        await self.lidar.stop()
        await self.hub.stop()
        self.link.close()
        if self.reader:
            self.reader.stop()
        if self._recorder:
            self._recorder.close()
            self._recorder = None
        self.control.save_seq()
        self._timer_resolution(False)
        log.info("操作端已退出")


# ================= CLI =================

def _apply_cli_overrides(cfg: Config, args: argparse.Namespace) -> None:
    if args.host:
        cfg.vehicle.host = args.host
    if args.port:
        cfg.vehicle.control_port = args.port
        cfg.vehicle.telemetry_port = args.port + 1
    if args.video:
        cfg.vehicle.video_url = args.video
        cfg.vehicle.video_urls = {}
    if args.lidar:
        cfg.vehicle.lidar_url = args.lidar
    if args.no_lidar:
        cfg.vehicle.lidar_url = ""
    if args.key:
        cfg.vehicle.session_key = args.key
    if args.session:
        cfg.vehicle.session_id = args.session
    if args.ui_port:
        cfg.ui.port = args.ui_port
    if args.no_video:
        cfg.video.enabled = False
    if args.no_gamepad:
        cfg.input.gamepad.enabled = False
    if args.open:
        cfg.ui.open_browser = True
    if args.log_level:
        cfg.logging.level = args.log_level
    if args.input_source:
        cfg.input.source = args.input_source


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="rdhost",
        description="远程驾驶操作端客户端（UDP 控制/遥测 + G29 + 视频代理 + 本地 Web UI）")
    p.add_argument("--config", default=str(Path("config") / "host.yaml"), help="配置文件路径")
    p.add_argument("--host", help="车端地址（覆盖配置）")
    p.add_argument("--port", type=int, help="车端控制端口（遥测=port+1）")
    p.add_argument("--video", help="车端视频 WS 地址，如 ws://172.22.90.99:8443")
    p.add_argument("--lidar", help="车端雷达 WS 地址，如 ws://10.66.0.2:8447")
    p.add_argument("--no-lidar", action="store_true", help="不连雷达")
    p.add_argument("--key", help="会话密钥")
    p.add_argument("--session", type=int, help="会话号")
    p.add_argument("--ui-port", type=int, help="本地 UI 端口")
    p.add_argument("--no-video", action="store_true", help="不连视频")
    p.add_argument("--no-gamepad", action="store_true", help="不启用 G29")
    p.add_argument("--open", action="store_true", help="启动后打开浏览器")
    p.add_argument("--log-level", default=None, help="DEBUG/INFO/WARN/ERROR")
    p.add_argument("--input-source", choices=["auto", "gamepad", "keyboard"])
    p.add_argument("--selftest", action="store_true", help="只跑协议测试向量后退出")
    p.add_argument("--print-config", action="store_true", help="打印生效配置后退出")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    _setup_console()
    args = build_arg_parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"配置错误: {e}", file=sys.stderr)
        return 2
    _apply_cli_overrides(cfg, args)

    if args.selftest:
        bad = 0
        for name, ok, detail in P.selftest(cfg.vehicle.session_key):
            print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")
            bad += 0 if ok else 1
        print(f"FAIL={bad}")
        return 1 if bad else 0
    if args.print_config:
        print(json.dumps({
            "vehicle": vars(cfg.vehicle), "control": vars(cfg.control),
            "ui": vars(cfg.ui), "video": vars(cfg.video), "input": {
                "source": cfg.input.source, "gamepad": vars(cfg.input.gamepad)},
        }, ensure_ascii=False, indent=2))
        return 0

    app = HostApp(cfg)
    app.setup_logging()
    try:
        asyncio.run(app.run())
    except KeyboardInterrupt:
        log.info("收到中断，已停止")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
