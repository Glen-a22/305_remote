"""操作端配置模型与加载（YAML，唯一配置入口 ``config/host.yaml``）。"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG: dict[str, Any] = {
    "vehicle": {
        # 车端地址：ZeroTier 实测 172.22.90.99；本机假车端用 127.0.0.1
        "host": "127.0.0.1",
        "control_port": 7000,
        "telemetry_port": 7001,
        "video_url": "ws://127.0.0.1:8443",
        # 多路视频：{front, rear, left, right} -> ws URL；为空则退回单路 video_url
        "video_urls": {},
        # 雷达点云 WS（车端 rd_lidar 的 8447）；空字符串表示不启用雷达面板
        "lidar_url": "ws://127.0.0.1:8447",
        "session_id": 1,
        "session_key": "CHANGE_ME",
    },
    "control": {
        "rate_hz": 50.0,
        "idle_rate_hz": 20.0,
        "probe_hz": 10.0,
        "max_speed_mps": 1.0,
        "max_reverse_mps": 0.4,
        "max_steer_deg": 30.0,
        "wheel_range_deg": 450.0,
        "steer_deadzone": 0.02,
        "throttle_deadzone": 0.03,
        "brake_threshold": 0.06,
        "arm_hold_ms": 700,
        "arm_timeout_ms": 2000,
        "disarm_hold_ms": 1000,
        "estop_burst_ms": 500,
        "telemetry_timeout_ms": 1000,
        "video_timeout_ms": 400,
        "require_video_for_arm": False,
        "deadman_required": True,
        "max_tx_pps": 150,
        # 弱网控制冗余：同一控制帧连发 N 份，错开 gap_ms，车端按 seq 去重
        "redundancy": 3,
        "redundancy_gap_ms": 4,
    },
    "input": {
        "source": "auto",  # auto | gamepad | keyboard
        "keyboard": {
            "steer_rate": 2.0,      # 每秒转满的比例
            "throttle_rate": 1.2,
            "brake_rate": 2.0,
        },
        "gamepad": {
            "enabled": True,
            "poll_hz": 100,
            "calibration_file": "config/g29.json",
            # 没有标定文件时直接使用 G29 内置默认映射（免标定）
            "use_defaults_when_uncalibrated": True,
            # 排挡杆学习结果（学习向导生成）
            "shifter_file": "config/shifter.json",
        },
    },
    "ui": {
        "bind": "127.0.0.1",
        "port": 7100,
        "status_hz": 20.0,
        "open_browser": False,
        "title": "远程驾驶 · 操作端",
    },
    "video": {
        "enabled": True,
        "reconnect_min_ms": 500,
        "reconnect_max_ms": 5000,
    },
    "logging": {
        "level": "INFO",
        "dir": "logs",
        "file": "rd_host.log",
        "flight_recorder": True,
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class ConfigError(ValueError):
    pass


@dataclass
class VehicleCfg:
    host: str = "127.0.0.1"
    control_port: int = 7000
    telemetry_port: int = 7001
    video_url: str = "ws://127.0.0.1:8443"
    video_urls: dict[str, str] = field(default_factory=dict)
    lidar_url: str = "ws://127.0.0.1:8447"
    session_id: int = 1
    session_key: str = "CHANGE_ME"


VIDEO_ORDER = ("front", "rear", "left", "right")
VIDEO_LABELS = {"front": "前视", "rear": "后视", "left": "左视", "right": "右视"}


@dataclass
class ControlCfg:
    rate_hz: float = 50.0
    idle_rate_hz: float = 20.0
    probe_hz: float = 10.0
    max_speed_mps: float = 1.0
    max_reverse_mps: float = 0.4
    max_steer_deg: float = 30.0
    wheel_range_deg: float = 450.0
    steer_deadzone: float = 0.02
    throttle_deadzone: float = 0.03
    brake_threshold: float = 0.06
    arm_hold_ms: int = 700
    arm_timeout_ms: int = 2000
    disarm_hold_ms: int = 1000
    estop_burst_ms: int = 500
    telemetry_timeout_ms: int = 1000
    video_timeout_ms: int = 400
    require_video_for_arm: bool = False
    deadman_required: bool = True
    max_tx_pps: int = 150
    redundancy: int = 3
    redundancy_gap_ms: int = 4


@dataclass
class KeyboardCfg:
    steer_rate: float = 2.0
    throttle_rate: float = 1.2
    brake_rate: float = 2.0


@dataclass
class GamepadCfg:
    enabled: bool = True
    poll_hz: float = 100.0
    calibration_file: str = "config/g29.json"
    use_defaults_when_uncalibrated: bool = True
    shifter_file: str = "config/shifter.json"


@dataclass
class InputCfg:
    source: str = "auto"
    keyboard: KeyboardCfg = field(default_factory=KeyboardCfg)
    gamepad: GamepadCfg = field(default_factory=GamepadCfg)


@dataclass
class UiCfg:
    bind: str = "127.0.0.1"
    port: int = 7100
    status_hz: float = 20.0
    open_browser: bool = False
    title: str = "远程驾驶 · 操作端"


@dataclass
class VideoCfg:
    enabled: bool = True
    reconnect_min_ms: int = 500
    reconnect_max_ms: int = 5000


@dataclass
class LogCfg:
    level: str = "INFO"
    dir: str = "logs"
    file: str = "rd_host.log"
    flight_recorder: bool = True


@dataclass
class Config:
    path: Path
    vehicle: VehicleCfg
    control: ControlCfg
    input: InputCfg
    ui: UiCfg
    video: VideoCfg
    logging: LogCfg

    @property
    def root(self) -> Path:
        """工程根目录（config/ 的上一级）。"""
        return self.path.parent.parent

    def resolve(self, p: str | Path) -> Path:
        p = Path(p)
        return p if p.is_absolute() else (self.root / p)

    @property
    def calibration_path(self) -> Path:
        return self.resolve(self.input.gamepad.calibration_file)

    def video_sources(self) -> list[dict[str, object]]:
        """返回视频源列表；未配置 video_urls 时退回单路 video_url（前视）。"""
        configured = self.vehicle.video_urls or {}
        if configured:
            out: list[dict[str, object]] = []
            for idx, name in enumerate(VIDEO_ORDER):
                url = str(configured.get(name) or "").strip()
                if url:
                    out.append({"id": idx, "name": name,
                                "label": VIDEO_LABELS.get(name, name), "url": url})
            return out
        return [{"id": 0, "name": "front", "label": VIDEO_LABELS["front"],
                 "url": self.vehicle.video_url}]

    def check(self) -> list[str]:
        c = self.control
        problems: list[str] = []
        if not (1 <= self.vehicle.control_port <= 65535):
            problems.append("vehicle.control_port 非法")
        if not (1 <= self.vehicle.telemetry_port <= 65535):
            problems.append("vehicle.telemetry_port 非法")
        if not (1 <= self.ui.port <= 65535):
            problems.append("ui.port 非法")
        if c.rate_hz < 20:
            problems.append("control.rate_hz 不得低于 20（车端 200ms 即减速、500ms 停车）")
        if c.max_speed_mps <= 0:
            problems.append("control.max_speed_mps 必须为正")
        if c.max_steer_deg <= 0 or c.max_steer_deg > 40:
            problems.append("control.max_steer_deg 应在 (0, 40]")
        if c.wheel_range_deg <= 0:
            problems.append("control.wheel_range_deg 必须为正")
        if c.arm_timeout_ms < 600:
            problems.append("control.arm_timeout_ms 至少 600ms（车端需保持 500ms）")
        if c.telemetry_timeout_ms > 3000:
            problems.append("control.telemetry_timeout_ms 过大（建议 1000ms）")
        if self.input.source not in ("auto", "gamepad", "keyboard"):
            problems.append("input.source 只能是 auto/gamepad/keyboard")
        if not self.vehicle.session_key:
            problems.append("vehicle.session_key 不能为空")
        if self.vehicle.session_key == "CHANGE_ME":
            problems.append("WARN: session_key 仍是默认值，上线前必须更换（客户端与车端同步）")
        if self.vehicle.lidar_url and not self.vehicle.lidar_url.startswith(("ws://", "wss://")):
            problems.append("vehicle.lidar_url 必须是 ws:// 或 wss:// 地址")
        return problems


def _build_section(cls, data: dict[str, Any]):
    known = {f.name for f in fields(cls)}
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"{cls.__name__} 含未知字段: {sorted(unknown)}")
    return cls(**data)


def load_config(path: str | Path) -> Config:
    path = Path(path).expanduser().resolve()
    raw: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as e:
            raise ConfigError(f"YAML 解析失败 {path}: {e}") from e
        if not isinstance(loaded, dict):
            raise ConfigError(f"配置文件顶层必须是映射: {path}")
        raw = loaded
    merged = _deep_merge(DEFAULT_CONFIG, raw)

    try:
        cfg = Config(
            path=path,
            vehicle=_build_section(VehicleCfg, merged["vehicle"]),
            control=_build_section(ControlCfg, merged["control"]),
            input=InputCfg(
                source=merged["input"]["source"],
                keyboard=_build_section(KeyboardCfg, merged["input"]["keyboard"]),
                gamepad=_build_section(GamepadCfg, merged["input"]["gamepad"]),
            ),
            ui=_build_section(UiCfg, merged["ui"]),
            video=_build_section(VideoCfg, merged["video"]),
            logging=_build_section(LogCfg, merged["logging"]),
        )
    except TypeError as e:
        raise ConfigError(f"配置字段类型错误: {e}") from e
    return cfg


def dump_default_config(path: str | Path) -> None:
    Path(path).write_text(
        yaml.safe_dump(DEFAULT_CONFIG, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
