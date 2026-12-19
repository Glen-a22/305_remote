"""多路视频通道：每路一个 WS 客户端连车端，把 hello 与 H.264/AVCC 帧转给浏览器。

浏览器 WebCodecs 硬解；本进程只做连接/重连、健康度统计、关键帧转发。
帧头 16B 的 reserved 字节（offset 3）由本进程写入 stream_id（0=前 1=后 2=左 3=右），
浏览器按这个字节把帧分给对应的解码器。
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
STREAM_ID_OFFSET = 3


class VideoStream:
    """一路车端视频 WS。"""

    def __init__(self, cfg: Config, sid: int, name: str, label: str, url: str,
                 on_hello: Callable[[int, dict], None],
                 on_frame: Callable[[int, bytes], None],
                 on_state: Optional[Callable[[int], None]] = None):
        self.cfg = cfg
        self.sid = sid
        self.name = name
        self.label = label
        self.url = url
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
        self._gap_times: deque[tuple[float, int]] = deque(maxlen=500)
        self._stop = False
        self._task: Optional[asyncio.Task] = None

    # ---- 生命周期 ----
    def start(self) -> None:
        self._stop = False
        self._task = asyncio.create_task(self._run(), name=f"video-{self.name}")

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
                        max_msg_size=8 * 1024 * 1024,
                        compress=0,
                        autoping=True,
                    ) as ws:
                        self._ws = ws
                        self.connected = True
                        self.error = ""
                        self.reconnects += 1
                        self.last_seq = None
                        if self.on_state:
                            self.on_state(self.sid)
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
                        self.on_state(self.sid)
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
            self.on_hello(self.sid, obj)

    def _handle_binary(self, data: bytes) -> None:
        if len(data) < VIDEO_HEADER or data[0] != VIDEO_MAGIC:
            return
        now = time.monotonic()
        seq = int.from_bytes(data[4:8], "little")
        flags = data[2]
        key = bool(flags & 1)
        if self.last_seq is not None:
            gap = (seq - self.last_seq) & 0xFFFFFFFF
            if 1 < gap < 100_000:
                self.gaps += gap - 1
                self._gap_times.append((now, gap - 1))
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
        # reserved 字节写入路号，浏览器据此分发
        packet = bytearray(data)
        packet[STREAM_ID_OFFSET] = self.sid & 0xFF
        self.on_frame(self.sid, bytes(packet))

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

    def gap_window(self, seconds: float = 5.0) -> dict:
        now = time.monotonic()
        cutoff = now - seconds
        gaps = sum(n for t, n in self._gap_times if t >= cutoff)
        frames = sum(1 for t in self._frame_times if t >= cutoff)
        return {"gap": gaps, "frames": frames,
                "gap_per_s": round(gaps / seconds, 1) if seconds > 0 else 0.0}

    def as_dict(self) -> dict:
        age = self.age_ms()
        gap_win = self.gap_window()
        return {
            "id": self.sid,
            "name": self.name,
            "label": self.label,
            "url": self.url,
            "connected": self.connected,
            "age_ms": None if age is None else round(age, 1),
            "fps": round(self.fps(), 1),
            "kbps": round(self.kbps(), 0),
            "frames": self.frames,
            "gaps": self.gaps,
            "gap_win": gap_win["gap"],
            "gap_per_s": gap_win["gap_per_s"],
            "frames_win": gap_win["frames"],
            "keyframes": self.keyframes,
            "reconnects": self.reconnects,
            "idr_requests": self.idr_requests,
            "codec": self.hello.get("codec", ""),
            "width": self.hello.get("width", 0),
            "height": self.hello.get("height", 0),
            "error": self.error,
        }


class VideoProxy:
    """多路视频代理：管理 front/rear/left/right 四路。"""

    def __init__(self, cfg: Config,
                 on_hello: Callable[[int, dict], None],
                 on_frame: Callable[[int, bytes], None],
                 on_state: Optional[Callable[[int], None]] = None):
        self.cfg = cfg
        self.on_hello = on_hello
        self.on_frame = on_frame
        self.on_state = on_state
        self.streams: dict[int, VideoStream] = {}
        for src in cfg.video_sources():
            sid = int(src["id"])
            self.streams[sid] = VideoStream(
                cfg, sid, str(src["name"]), str(src["label"]), str(src["url"]),
                on_hello, on_frame, on_state)
        self.enabled = bool(cfg.video.enabled and self.streams)

    def start(self) -> None:
        if not self.enabled:
            return
        for stream in self.streams.values():
            stream.start()

    async def stop(self) -> None:
        if not self.streams:
            return
        await asyncio.gather(*(s.stop() for s in self.streams.values()),
                             return_exceptions=True)

    async def request_idr(self, sid: Optional[int] = None) -> bool:
        if sid is None:
            if not self.streams:
                return False
            results = await asyncio.gather(*(s.request_idr() for s in self.streams.values()))
            return any(results)
        stream = self.streams.get(int(sid))
        return bool(await stream.request_idr()) if stream else False

    def age_ms(self) -> Optional[float]:
        ages = [a for a in (s.age_ms() for s in self.streams.values()) if a is not None]
        return max(ages) if ages else None

    def as_dict(self) -> dict:
        streams = [s.as_dict() for s in self.streams.values()]
        front = self.streams.get(0) or (next(iter(self.streams.values())) if self.streams else None)
        lost = [s["name"] for s in streams if not s["connected"]]
        errors = [s["error"] for s in streams if s["error"]]
        ages = [a for a in (s.age_ms() for s in self.streams.values()) if a is not None]
        return {
            "connected": bool(streams) and all(s["connected"] for s in streams),
            "any_connected": any(s["connected"] for s in streams),
            "enabled": self.enabled,
            "age_ms": None if not ages else round(max(ages), 1),
            "fps": round(front.fps(), 1) if front else 0.0,
            "kbps": round(sum(s["kbps"] for s in streams), 0),
            "frames": sum(s["frames"] for s in streams),
            "gaps": sum(s["gaps"] for s in streams),
            "gap_win": sum(s["gap_win"] for s in streams),
            "gap_per_s": round(sum(s["gap_per_s"] for s in streams), 1),
            "frames_win": sum(s["frames_win"] for s in streams),
            "keyframes": sum(s["keyframes"] for s in streams),
            "reconnects": sum(s["reconnects"] for s in streams),
            "idr_requests": sum(s["idr_requests"] for s in streams),
            "codec": front.hello.get("codec", "") if front else "",
            "width": front.hello.get("width", 0) if front else 0,
            "height": front.hello.get("height", 0) if front else 0,
            "error": "; ".join(errors[:2]),
            "url": front.url if front else "",
            "lost": lost,
            "streams": streams,
        }
