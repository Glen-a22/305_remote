"""雷达通道：连车端 WS 8447，把点云帧与 hello 原样转给浏览器。

车端帧格式（见 rd_remote/lidar_node.py）：
  8B 头: magic('L'=0x4C) ver flags rsvd count(u16 LE) rsvd2(u16 LE)
  每点 6B: x_cm(i16 LE) y_cm(i16 LE) z_cm(i16 LE)

浏览器按首字节区分 0x56（视频）/ 0x4C（雷达），本进程只做连接、重连和统计。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from typing import Callable, Optional

import aiohttp

from .config import Config

LIDAR_MAGIC = 0x4C
LIDAR_HEADER = 8


class LidarProxy:
    def __init__(self, cfg: Config,
                 on_hello: Callable[[dict], None],
                 on_frame: Callable[[bytes], None],
                 on_state: Optional[Callable[[bool], None]] = None):
        self.cfg = cfg
        self.url = str(cfg.vehicle.lidar_url or "").strip()
        self.on_hello = on_hello
        self.on_frame = on_frame
        self.on_state = on_state
        self.enabled = bool(self.url)
        self.connected = False
        self.hello: dict = {}
        self.error = ""
        self.frames = 0
        self.bytes = 0
        self.points = 0
        self.last_frame_at = 0.0
        self.connected_at = 0.0
        self.reconnects = 0
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._task: Optional[asyncio.Task] = None
        self._stop = False
        self._frame_times: deque[float] = deque(maxlen=120)
        self._byte_times: deque[tuple[float, int]] = deque(maxlen=240)

    # ---- 生命周期 ----
    def start(self) -> None:
        if not self.enabled:
            return
        self._stop = False
        self._task = asyncio.create_task(self._run(), name="lidar")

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
                        self.url,
                        heartbeat=10.0,
                        max_msg_size=1 << 20,
                        compress=0,
                        autoping=True,
                    ) as ws:
                        self._ws = ws
                        self.connected = True
                        self.error = ""
                        self.reconnects += 1
                        self.connected_at = time.monotonic()
                        self._frame_times.clear()
                        self._byte_times.clear()
                        if self.on_state:
                            self.on_state(True)
                        backoff = self.cfg.video.reconnect_min_ms / 1000.0
                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                self._handle_text(msg.data)
                            elif msg.type == aiohttp.WSMsgType.BINARY:
                                self._handle_binary(msg.data)
                            elif msg.type in (aiohttp.WSMsgType.CLOSED,
                                              aiohttp.WSMsgType.ERROR):
                                break
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.error = f"{type(e).__name__}: {e}"
                finally:
                    self.connected = False
                    self._ws = None
                    if self.on_state:
                        self.on_state(False)
                if self._stop:
                    break
                await asyncio.sleep(backoff)
                backoff = min(self.cfg.video.reconnect_max_ms / 1000.0, backoff * 1.7)

    def _handle_text(self, data: str) -> None:
        try:
            obj = json.loads(data)
        except ValueError:
            return
        if obj.get("type") in ("lidar_hello", "hello"):
            obj["type"] = "lidar_hello"
            self.hello = obj
            self.on_hello(obj)

    def _handle_binary(self, data: bytes) -> None:
        if len(data) < LIDAR_HEADER or data[0] != LIDAR_MAGIC:
            return
        now = time.monotonic()
        n = int.from_bytes(data[4:6], "little")
        self.frames += 1
        self.bytes += len(data)
        self.points = n
        self.last_frame_at = now
        self._frame_times.append(now)
        self._byte_times.append((now, len(data)))
        self.on_frame(data)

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
            "enabled": self.enabled,
            "url": self.url,
            "connected": self.connected,
            "age_ms": None if age is None else round(age, 1),
            "fps": round(self.fps(), 1),
            "kbps": round(self.kbps(), 0),
            "points": self.points,
            "frames": self.frames,
            "reconnects": self.reconnects,
            "connected_s": (None if not self.connected_at else
                            round(time.monotonic() - self.connected_at, 1)),
            "range_m": self.hello.get("range_m"),
            "frame": self.hello.get("frame", ""),
            "error": self.error,
        }
