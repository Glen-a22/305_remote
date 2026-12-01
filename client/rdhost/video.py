"""视频通道：作为 WS 客户端连车端 8443，把 hello 与 H.264/AVCC 帧原样转给浏览器。

操作端不做解码（浏览器 WebCodecs 硬件解码），只做：
* 连接/重连与健康度统计（帧龄、fps、码率、seq 断点）；
* 关键帧请求转发；
* 首帧非 IDR 的原样转发（由浏览器等关键帧）。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from typing import Callable, Optional

import aiohttp

from .config import Config

VIDEO_MAGIC = 0x56
VIDEO_HEADER = 16


class VideoProxy:
    def __init__(self, cfg: Config,
                 on_hello: Callable[[dict], None],
                 on_frame: Callable[[bytes], None],
                 on_state: Optional[Callable[[], None]] = None):
        self.cfg = cfg
        self.on_hello = on_hello
        self.on_frame = on_frame
        self.on_state = on_state
        self.connected = False
        self.hello: dict = {}
        self.error = ""
        self.frames = 0
        self.bytes = 0
        self.gaps = 0
        self.decode_errors = 0
        self.last_seq: Optional[int] = None
        self.last_frame_at = 0.0
        self.first_frame_at = 0.0
        self.last_key_at = 0.0
        self.keyframes = 0
        self.reconnects = 0
        self.idr_requests = 0
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._frame_times: deque[float] = deque(maxlen=240)
        self._byte_times: deque[tuple[float, int]] = deque(maxlen=240)
        self._stop = False
        self._task: Optional[asyncio.Task] = None

    # ---- 生命周期 ----
    def start(self) -> None:
        if not self.cfg.video.enabled:
            return
        self._stop = False
        self._task = asyncio.create_task(self._run(), name="video-proxy")

    async def stop(self) -> None:
        self._stop = True
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        self.connected = False

    # ---- 主循环 ----
    async def _run(self) -> None:
        backoff = self.cfg.video.reconnect_min_ms / 1000.0
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=4.0, sock_read=None)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while not self._stop:
                try:
                    async with session.ws_connect(
                        self.cfg.vehicle.video_url,
                        heartbeat=10.0,
                        max_msg_size=8 * 1024 * 1024,
                        compress=0,
                        autoping=True,
                    ) as ws:
                        self._ws = ws
                        self.connected = True
                        self.error = ""
                        self.reconnects += 1
                        self.last_seq = None  # 新连接：车端可能已重启，seq 从零开始
                        if self.on_state:
                            self.on_state()
                        backoff = self.cfg.video.reconnect_min_ms / 1000.0
                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                self._handle_text(msg.data)
                            elif msg.type == aiohttp.WSMsgType.BINARY:
                                self._handle_binary(msg.data)
                            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                break
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.error = f"{type(e).__name__}: {e}"
                finally:
                    self.connected = False
                    self._ws = None
                    if self.on_state:
                        self.on_state()
                if self._stop:
                    break
                await asyncio.sleep(backoff)
                backoff = min(self.cfg.video.reconnect_max_ms / 1000.0, backoff * 1.7)

    def _handle_text(self, data: str) -> None:
        try:
            obj = json.loads(data)
        except ValueError:
            return
        if obj.get("type") == "hello":
            self.hello = obj
            self.on_hello(obj)

    def _handle_binary(self, data: bytes) -> None:
        if len(data) < VIDEO_HEADER or data[0] != VIDEO_MAGIC:
            return
        now = time.monotonic()
        seq = int.from_bytes(data[4:8], "little")
        flags = data[2]
        key = bool(flags & 1)
        if self.last_seq is not None:
            gap = (seq - self.last_seq) & 0xFFFFFFFF
            # 车端重启后 seq 归零，差值会变成 ~2^32；只统计合理的前向缺口
            if 1 < gap < 100_000:
                self.gaps += gap - 1
        self.last_seq = seq
        self.frames += 1
        self.bytes += len(data)
        self._frame_times.append(now)
        self._byte_times.append((now, len(data)))
        if not self.first_frame_at:
            self.first_frame_at = now
        self.last_frame_at = now
        if key:
            self.keyframes += 1
            self.last_key_at = now
        self.on_frame(data)

    # ---- 请求关键帧 ----
    async def request_idr(self) -> bool:
        self.idr_requests += 1
        ws = self._ws
        if ws is None or ws.closed:
            return False
        try:
            await ws.send_str('{"type":"idr"}')
            return True
        except Exception:
            return False

    # ---- 健康度 ----
    def age_ms(self) -> Optional[float]:
        if not self.last_frame_at:
            return None
        return (time.monotonic() - self.last_frame_at) * 1000.0

    def fps(self) -> float:
        ts = list(self._frame_times)
        if len(ts) < 2:
            return 0.0
        span = ts[-1] - ts[0]
        return (len(ts) - 1) / span if span > 0 else 0.0

    def kbps(self) -> float:
        now = time.monotonic()
        recent = [(t, n) for t, n in self._byte_times if now - t <= 2.0]
        if len(recent) < 2:
            return 0.0
        span = recent[-1][0] - recent[0][0]
        if span <= 0:
            return 0.0
        return sum(n for _, n in recent) * 8 / span / 1000.0

    def as_dict(self) -> dict:
        age = self.age_ms()
        return {
            "connected": self.connected,
            "age_ms": None if age is None else round(age, 1),
            "fps": round(self.fps(), 1),
            "kbps": round(self.kbps(), 0),
            "frames": self.frames,
            "gaps": self.gaps,
            "keyframes": self.keyframes,
            "reconnects": self.reconnects,
            "idr_requests": self.idr_requests,
            "codec": self.hello.get("codec", ""),
            "width": self.hello.get("width", 0),
            "height": self.hello.get("height", 0),
            "error": self.error,
            "url": self.cfg.vehicle.video_url,
        }
