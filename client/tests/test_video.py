"""视频代理统计测试：车端重启后 seq 归零不能把 gaps 撑爆。"""

from __future__ import annotations

import struct
from pathlib import Path

from rdhost.config import load_config
from rdhost.video import VideoProxy

ROOT = Path(__file__).resolve().parent.parent


def frame(seq: int, key: bool = True) -> bytes:
    return struct.pack("<BBBB I Q", 0x56, 1, 1 if key else 0, 0, seq, seq * 1000) + b"\x00\x00\x00\x01\x65\x88"


def make_proxy() -> VideoProxy:
    cfg = load_config(ROOT / "config" / "host.yaml")
    return VideoProxy(cfg, lambda h: None, lambda d: None)


def test_gap_counting_normal():
    vp = make_proxy()
    for s in (100, 101, 102, 105):
        vp._handle_binary(frame(s))
    assert vp.frames == 4
    assert vp.gaps == 2  # 102 -> 105 缺 2 帧


def test_gap_ignores_sequence_reset():
    vp = make_proxy()
    vp._handle_binary(frame(4_000_000_000))
    vp._handle_binary(frame(5))
    assert vp.frames == 2
    assert vp.gaps == 0  # 车端重启，不能把 2^32 的差算成丢包


def test_ignores_non_video_magic():
    vp = make_proxy()
    vp._handle_binary(b"\x00" * 32)
    assert vp.frames == 0
