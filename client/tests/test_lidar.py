"""雷达代理：帧解析与 hello 处理（不依赖网络）。"""
import json
import struct
from pathlib import Path

from rdhost.config import load_config
from rdhost.lidar import LIDAR_MAGIC, LidarProxy

ROOT = Path(__file__).resolve().parent.parent
WAN = ROOT / "config" / "wan.yaml"
MOCK = ROOT / "config" / "mock.yaml"


def make_proxy():
    cfg = load_config(WAN)
    hellos = []
    frames = []
    states = []
    proxy = LidarProxy(cfg, hellos.append, frames.append, states.append)
    return proxy, hellos, frames, states


def frame(points):
    body = b"".join(struct.pack("<hhh", *p) for p in points)
    return struct.pack("<BBBBHH", LIDAR_MAGIC, 1, 0, 0, len(points), 0) + body


def test_wan_config_has_lidar_url():
    cfg = load_config(WAN)
    assert cfg.vehicle.lidar_url == "ws://10.66.0.2:8447"
    assert not [p for p in cfg.check() if "lidar_url" in p]


def test_handle_binary_counts_points():
    proxy, _hellos, frames, _states = make_proxy()
    packet = frame([(100, -50, 0), (-200, 300, 150)])
    proxy._handle_binary(packet)
    assert len(frames) == 1
    assert frames[0] == packet
    assert proxy.frames == 1
    assert proxy.points == 2
    assert proxy.bytes == len(packet)
    assert proxy.age_ms() is not None


def test_handle_binary_rejects_short_or_bad_magic():
    proxy, _hellos, frames, _states = make_proxy()
    proxy._handle_binary(b"")
    proxy._handle_binary(struct.pack("<BBBBHH", 0x56, 1, 0, 0, 1, 0) + b"\x00" * 6)
    assert frames == []
    assert proxy.frames == 0


def test_handle_text_lidar_hello():
    proxy, hellos, _frames, _states = make_proxy()
    proxy._handle_text(json.dumps({"type": "hello", "range_m": 8.0, "points": 12}))
    assert hellos and hellos[0]["type"] == "lidar_hello"
    assert hellos[0]["range_m"] == 8.0


def test_disabled_when_url_empty():
    cfg = load_config(MOCK)
    proxy = LidarProxy(cfg, lambda _h: None, lambda _f: None)
    assert proxy.enabled is False
    assert proxy.as_dict()["enabled"] is False
