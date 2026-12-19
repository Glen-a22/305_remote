"""视频代理统计测试：车端重启后 seq 归零不能把 gaps 撑爆。"""

from __future__ import annotations

import struct
from pathlib import Path

from rdhost.config import load_config
from rdhost.video import VideoProxy, VideoStream

ROOT = Path(__file__).resolve().parent.parent


def frame(seq: int, key: bool = True) -> bytes:
    return struct.pack("<BBBB I Q", 0x56, 1, 1 if key else 0, 0, seq, seq * 1000) + b"\x00\x00\x00\x01\x65\x88"


def make_stream() -> VideoStream:
    cfg = load_config(ROOT / "config" / "host.yaml")
    proxy = VideoProxy(cfg, lambda sid, h: None, lambda sid, d: None)
    return proxy.streams[0]


def test_gap_counting_normal():
    stream = make_stream()
    for s in (100, 101, 102, 105):
        stream._handle_binary(frame(s))
    assert stream.frames == 4
    assert stream.gaps == 2  # 102 -> 105 缺 2 帧


def test_gap_ignores_sequence_reset():
    stream = make_stream()
    stream._handle_binary(frame(4_000_000_000))
    stream._handle_binary(frame(5))
    assert stream.frames == 2
    assert stream.gaps == 0  # 车端重启，不能把 2^32 的差算成丢包


def test_ignores_non_video_magic():
    stream = make_stream()
    stream._handle_binary(b"\x00" * 32)
    assert stream.frames == 0
