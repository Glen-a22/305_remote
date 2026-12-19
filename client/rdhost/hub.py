"""本地 UI 网关：HTTP 静态页 + WebSocket（127.0.0.1:7100）。

浏览器只连本机回环地址，会话密钥永远留在本进程内存里（设计文档 5.7 方案 A）。
每个客户端一个发送队列：视频帧在拥塞时丢弃（实时性优先），状态与控制回执不丢。
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Awaitable, Callable, Optional

from aiohttp import WSMsgType, web

from .config import Config

log = logging.getLogger("rdhub")

QUEUE_SIZE = 240


class ClientConn:
    def __init__(self, ws: web.WebSocketResponse):
        self.ws = ws
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_SIZE)
        self.task: Optional[asyncio.Task] = None
        self.dropped = 0
        self.focused = True

    def _put(self, kind: str, payload) -> None:
        try:
            self.queue.put_nowait((kind, payload))
        except asyncio.QueueFull:
            self.dropped += 1

    def send_text(self, text: str) -> None:
        self._put("text", text)

    def send_json(self, obj: dict) -> None:
        self._put("text", json.dumps(obj, ensure_ascii=False, separators=(",", ":")))

    def send_bytes(self, data: bytes) -> None:
        self._put("bytes", data)

    async def writer(self) -> None:
        try:
            while True:
                kind, payload = await self.queue.get()
                if self.ws.closed:
                    return
                if kind == "text":
                    await self.ws.send_str(payload)
                else:
                    await self.ws.send_bytes(payload)
        except (asyncio.CancelledError, ConnectionResetError):
            return
        except Exception as e:  # pragma: no cover
            log.debug("客户端发送失败: %s", e)

    async def close(self) -> None:
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass


class Hub:
    def __init__(self, cfg: Config, web_dir: Path,
                 command_handler: Optional[Callable[[ClientConn, dict], Awaitable[None]]] = None):
        self.cfg = cfg
        self.web_dir = web_dir
        self.command_handler = command_handler
        self.clients: set[ClientConn] = set()
        self.latest_status: dict = {}
        self.latest_host_hello: dict = {}
        self.latest_video_hellos: dict[int, dict] = {}
        self.latest_lidar_hello: dict = {}
        self.latest_events: list[dict] = []
        self.app = self._build_app()
        self.runner: Optional[web.AppRunner] = None

    # ---- Web 应用 ----
    def _build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self._index)
        app.router.add_get("/app.js", self._file("app.js", "application/javascript"))
        app.router.add_get("/style.css", self._file("style.css", "text/css"))
        app.router.add_get("/api/status", self._api_status)
        app.router.add_get("/api/health", self._api_health)
        app.router.add_get("/ws", self._ws_handler)
        return app

    def _file(self, name: str, content_type: str):
        async def handler(_request: web.Request) -> web.StreamResponse:
            path = self.web_dir / name
            if not path.exists():
                raise web.HTTPNotFound()
            return web.FileResponse(path, headers={"Content-Type": content_type,
                                                   "Cache-Control": "no-store"})
        return handler

    async def _index(self, _request: web.Request) -> web.StreamResponse:
        path = self.web_dir / "index.html"
        if not path.exists():
            return web.Response(text="UI 未安装：缺少 web/index.html", status=500)
        return web.FileResponse(path, headers={"Cache-Control": "no-store"})

    async def _api_status(self, _request: web.Request) -> web.Response:
        return web.json_response(self.latest_status, dumps=lambda o: json.dumps(o, ensure_ascii=False))

    async def _api_health(self, _request: web.Request) -> web.Response:
        return web.json_response({
            "ok": True,
            "clients": len(self.clients),
            "video_streams": len(self.latest_video_hellos),
            "lidar": bool(self.latest_lidar_hello),
        })

    async def _ws_handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=15.0, max_msg_size=1 << 20)
        await ws.prepare(request)
        conn = ClientConn(ws)
        conn.task = asyncio.create_task(conn.writer(), name="ws-writer")
        self.clients.add(conn)
        log.info("UI 已连接: %s（当前 %d 个）", request.remote, len(self.clients))
        if self.latest_host_hello:
            conn.send_json(self.latest_host_hello)
        if self.latest_status:
            conn.send_json(self.latest_status)
        for sid, hello in self.latest_video_hellos.items():
            conn.send_json(self._video_hello_msg(sid, hello))
        if self.latest_lidar_hello:
            conn.send_json(self.latest_lidar_hello)
        if self.latest_events:
            conn.send_json({"type": "events", "items": self.latest_events[-20:]})
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    await self._on_text(conn, msg.data)
                elif msg.type == WSMsgType.BINARY:
                    pass
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break
        finally:
            self.clients.discard(conn)
            await conn.close()
            log.info("UI 断开: %s（剩余 %d 个）", request.remote, len(self.clients))
        return ws

    async def _on_text(self, conn: ClientConn, text: str) -> None:
        try:
            cmd = json.loads(text)
        except ValueError:
            return
        if not isinstance(cmd, dict):
            return
        name = str(cmd.get("cmd", ""))
        if name == "focus":
            conn.focused = bool(cmd.get("focused", True))
        if self.command_handler is None:
            return
        try:
            await self.command_handler(conn, cmd)
        except Exception:
            log.exception("处理 UI 指令失败: %s", cmd)

    # ---- 广播 ----
    def _broadcast(self, kind: str, payload) -> None:
        for conn in list(self.clients):
            if kind == "text":
                conn.send_text(payload)
            else:
                conn.send_bytes(payload)

    def broadcast_status(self, status: dict) -> None:
        self.latest_status = status
        self._broadcast("text", json.dumps(status, ensure_ascii=False, separators=(",", ":")))

    def broadcast_event(self, event: dict) -> None:
        self.latest_events.append(event)
        if len(self.latest_events) > 40:
            del self.latest_events[: len(self.latest_events) - 40]
        self._broadcast("text", json.dumps(event, ensure_ascii=False, separators=(",", ":")))

    def broadcast_video(self, data: bytes) -> None:
        self._broadcast("bytes", data)

    def broadcast_lidar_hello(self, hello: dict) -> None:
        self.latest_lidar_hello = hello
        self._broadcast("text", json.dumps(hello, ensure_ascii=False, separators=(",", ":")))

    def broadcast_lidar(self, data: bytes) -> None:
        self._broadcast("bytes", data)

    def _video_hello_msg(self, sid: int, hello: dict) -> dict:
        # 车端 hello 自带 "type":"hello"；这里必须覆盖成 video_hello 并带路号
        return {**hello, "type": "video_hello", "stream": sid,
                "name": hello.get("name") or {0: "front", 1: "rear", 2: "left", 3: "right"}.get(sid, str(sid))}

    def broadcast_video_hello(self, sid: int, hello: dict) -> None:
        self.latest_video_hellos[sid] = hello
        msg = self._video_hello_msg(sid, hello)
        self._broadcast("text", json.dumps(msg, ensure_ascii=False, separators=(",", ":")))

    # ---- 生命周期 ----
    async def start(self) -> None:
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, self.cfg.ui.bind, self.cfg.ui.port)
        await site.start()
        log.info("UI 网关已启动: http://%s:%d/", self.cfg.ui.bind, self.cfg.ui.port)

    async def stop(self) -> None:
        for conn in list(self.clients):
            try:
                await conn.ws.close()
            except Exception:
                pass
            await conn.close()
        self.clients.clear()
        if self.runner:
            await self.runner.cleanup()
            self.runner = None
