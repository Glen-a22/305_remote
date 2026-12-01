"""H.264/AVCC 夹具测试：保证假车端能回放真实编码流，覆盖 WebCodecs 解码路径。"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import mock_vehicle

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "h264_320x180.json"


def load() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_fixture_is_valid_avcc_stream():
    d = load()
    assert d["codec"].startswith("avc1.")
    assert (d["width"], d["height"]) == (320, 180)
    assert len(d["frames"]) >= 30
    types = [f["type"] for f in d["frames"]]
    assert types[0] == "key"
    assert "key" in types and "delta" in types

    avcc = base64.b64decode(d["avcc"])
    assert avcc[0] == 1, "AVCDecoderConfigurationRecord 必须以 version=1 开头"
    assert len(avcc) >= 7

    for f in d["frames"]:
        raw = base64.b64decode(f["data"])
        assert raw, "空帧"
        # AVCC: [4B 大端长度][NAL] 重复，长度必须落在载荷内
        length = int.from_bytes(raw[:4], "big")
        assert 0 < length <= len(raw) - 4
        assert raw[4] & 0x1F in (1, 5, 6, 7, 8, 9), "NAL unit type 异常"


def test_mock_can_load_fixture_as_video_source():
    args = mock_vehicle.build_parser().parse_args(["--video-fixture", str(FIXTURE)])
    veh = mock_vehicle.MockVehicle(args)
    fx = veh._load_fixture()
    assert fx is not None
    assert fx["codec"].startswith("avc1.")
    assert fx["fps"] == 30
    kind, payload = fx["frames"][0]
    assert kind == "key" and payload
    assert veh.video_fps == 30  # telemetry 里的 fps 字段应与夹具一致
