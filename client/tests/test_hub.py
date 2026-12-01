"""UI 网关测试：车端 hello 转发不能被子消息的 type 覆盖。"""

from __future__ import annotations

import json
from pathlib import Path

from rdhost.config import load_config
from rdhost.hub import Hub

ROOT = Path(__file__).resolve().parent.parent


def test_vehicle_hello_type_not_overwritten():
    cfg = load_config(ROOT / "config" / "host.yaml")
    hub = Hub(cfg, ROOT / "web")
    captured: list[tuple[str, str]] = []
    hub._broadcast = lambda kind, payload: captured.append((kind, payload))  # type: ignore[method-assign]

    hub.broadcast_vehicle_hello({"type": "hello", "codec": "avc1.424028",
                                 "width": 1920, "height": 1080})
    assert len(captured) == 1
    kind, payload = captured[0]
    assert kind == "text"
    obj = json.loads(payload)
    # 车端 hello 自带 type=hello，转发时必须改写为 vehicle_hello，否则浏览器不会初始化解码器
    assert obj["type"] == "vehicle_hello"
    assert obj["codec"] == "avc1.424028"
    assert obj["width"] == 1920
    assert hub.latest_vehicle_hello["codec"] == "avc1.424028"
