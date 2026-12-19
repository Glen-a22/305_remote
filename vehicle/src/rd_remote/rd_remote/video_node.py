"""rd_video_node：GMSL 相机 -> Jetson 硬编码 -> WebSocket(H.264/AVCC) -> 浏览器 WebCodecs。

为什么不是 WebRTC：
  1. 本机 GStreamer 1.20 的 webrtcbin 在 PyGObject 下 sink pad 无法按需申请，
     实测 request_pad_simple("sink_0") 返回 None，集成成本高、风险大；
  2. ZeroTier 已提供 L3 直连，WebRTC 最难的 NAT 穿透用不上；
  3. WebSocket + WebCodecs 在 Chrome/Edge 上零安装、可硬解，协议可控、易调试。

代价：TCP 承载，弱网下有队头阻塞。因此本节点只作为 P0 视频通道，
设计文档中的 WebRTC 方案作为 P1（接口已按同一套"配置+帧"模型设计，替换成本低）。

视频帧格式（二进制 WS 消息）
  16B 头: magic('V') ver flags reserved seq(u32 LE) pts_ns(u64 LE)
  载荷  : AVCC（每个 NAL 前 4 字节大端长度）
配置消息（连接后立即下发，JSON 文本）
  {"type":"hello","codec":"avc1.42E01E","width":1920,"height":1080,
   "fps":30,"avcc":"<base64>","header":"VBIQ"}
"""

from __future__ import annotations

import asyncio
import base64
import struct
import threading
import time
from typing import List, Optional

import rclpy
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import HistoryPolicy, QoSProfile, ReliabilityPolicy

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

from rd_msgs.msg import VideoStatus  # noqa: E402

VIDEO_HDR = struct.Struct("<BBBBIQ")  # 16B: magic, ver, flags, rsvd, seq, pts_ns
VIDEO_MAGIC = ord("V")
VIDEO_VERSION = 1
FLAG_KEY = 1 << 0


def _split_annexb(data: bytes) -> List[bytes]:
    """按 00 00 01 / 00 00 00 01 切分 Annex-B，返回不含起始码的 NAL 列表。"""
    nals: List[bytes] = []
    i = 0
    n = len(data)
    starts = []
    while i < n - 3:
        if data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 1:
            starts.append(i + 3)
            i += 3
        else:
            i += 1
    for idx, s in enumerate(starts):
        e = starts[idx + 1] - 3 if idx + 1 < len(starts) else n
        while e > s and data[e - 1] == 0:
            e -= 1
        if e > s:
            nals.append(data[s:e])
    return nals


def _nal_type(nal: bytes) -> int:
    return nal[0] & 0x1F if nal else 0


def _build_avcc(sps: bytes, pps: bytes) -> bytes:
    return (b"\x01" + sps[1:4] + b"\xff\xe1"
            + struct.pack(">H", len(sps)) + sps
            + b"\x01" + struct.pack(">H", len(pps)) + pps)


class VideoNode(Node):
    def __init__(self) -> None:
        super().__init__("rd_video_node")

        self.declare_parameter("device", "/dev/video0")
        self.declare_parameter("width", 1920)
        self.declare_parameter("height", 1080)
        self.declare_parameter("fps", 30)
        self.declare_parameter("bitrate", 3500000)
        self.declare_parameter("ws_port", 8443)
        self.declare_parameter("ws_host", "0.0.0.0")
        self.declare_parameter("use_hw_encoder", True)
        # 输出分辨率：0 表示与采集分辨率一致；侧视可编码 1280x720 以降低 NVENC 负载
        self.declare_parameter("out_width", 0)
        self.declare_parameter("out_height", 0)
        self.declare_parameter("min_fps", 15.0)          # 低于此值视为"睁眼瞎"
        self.declare_parameter("fps_guard_sec", 5.0)     # 持续多久判定降级
        self.declare_parameter("fps_warmup_sec", 6.0)    # 启动预热，避免误判
        self.declare_parameter("pixel_format", "UYVY")   # UYVY / YUYV / MJPG

        g = self.get_parameter
        self.device = g("device").value
        self.width = int(g("width").value)
        self.height = int(g("height").value)
        out_w = int(g("out_width").value)
        out_h = int(g("out_height").value)
        self.out_width = out_w if out_w > 0 else self.width
        self.out_height = out_h if out_h > 0 else self.height
        self.fps = int(g("fps").value)
        self.bitrate = int(g("bitrate").value)
        self.ws_host = g("ws_host").value
        self.ws_port = int(g("ws_port").value)
        self.use_hw = bool(g("use_hw_encoder").value)
        self.min_fps = float(g("min_fps").value)
        self.fps_guard_sec = float(g("fps_guard_sec").value)
        self.fps_warmup_sec = float(g("fps_warmup_sec").value)
        self.pixel_format = str(g("pixel_format").value).upper()

        qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE,
                         history=HistoryPolicy.KEEP_LAST)
        self.pub_status = self.create_publisher(VideoStatus, "/rd/video_status", qos)

        Gst.init(None)
        self.pipeline: Optional[Gst.Pipeline] = None
        self.appsink: Optional[Gst.Element] = None
        self.encoder: Optional[Gst.Element] = None

        self._sps = b""
        self._pps = b""
        self._avcc = b""
        self._codec = ""
        self._seq = 0
        self._last_frame = 0.0
        self._frames = 0
        self._bytes = 0
        self._fps_calc = 0.0
        self._fps_now = 0
        self._kbps = 0
        self._force_idr = threading.Event()
        self._t_start = time.monotonic()
        self._low_fps_since = 0.0
        self._degraded = False
        self._viewers: list = []   # 注意：不能用 _clients，rclpy.Node 内部已占用该名字
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop = threading.Event()

        self._ws_thread = threading.Thread(target=self._ws_main, name="ws-server", daemon=True)
        self._ws_thread.start()

        self._build_pipeline()
        self.create_timer(0.2, self._status_tick)

    # ---------------- GStreamer ----------------
    def _build_pipeline(self) -> None:
        fmt = self.pixel_format
        if fmt in ("MJPG", "MJPEG"):
            src_caps = "image/jpeg,width=%d,height=%d,framerate=%d/1" % (
                self.width, self.height, self.fps)
            pre = "jpegdec ! "
        elif fmt == "YUYV":
            src_caps = "video/x-raw,format=YUY2,width=%d,height=%d,framerate=%d/1" % (
                self.width, self.height, self.fps)
            pre = ""
        else:  # UYVY（GMSL 相机默认）
            src_caps = "video/x-raw,format=UYVY,width=%d,height=%d,framerate=%d/1" % (
                self.width, self.height, self.fps)
            pre = ""
        if self.use_hw:
            enc = ("nvv4l2h264enc name=enc bitrate=%d control-rate=1 insert-sps-pps=1 "
                   "idrinterval=%d maxperf-enable=1 preset-level=0" % (self.bitrate, self.fps))
            if (self.out_width, self.out_height) != (self.width, self.height):
                out_caps = ("video/x-raw(memory:NVMM),width=%d,height=%d,format=NV12"
                            % (self.out_width, self.out_height))
            else:
                out_caps = "video/x-raw(memory:NVMM),format=NV12"
            conv = pre + "nvvidconv ! " + out_caps
        else:
            enc = "x264enc name=enc tune=zerolatency speed-preset=ultrafast bitrate=%d" % (self.bitrate // 1000)
            if (self.out_width, self.out_height) != (self.width, self.height):
                conv = (pre + "videoconvert ! videoscale ! "
                        "video/x-raw,width=%d,height=%d,format=I420"
                        % (self.out_width, self.out_height))
            else:
                conv = pre + "videoconvert ! video/x-raw,format=I420"

        desc = (
            "v4l2src device=%s io-mode=2 do-timestamp=true ! %s ! %s ! %s ! "
            "h264parse config-interval=-1 ! "
            "appsink name=sink emit-signals=true sync=false max-buffers=2 drop=true"
            % (self.device, src_caps, conv, enc)
        )
        try:
            self.pipeline = Gst.parse_launch(desc)
        except Exception as exc:  # noqa: BLE001
            self.get_logger().error("管线创建失败: %s" % exc)
            self.pipeline = None
            return

        self.appsink = self.pipeline.get_by_name("sink")
        # 必须用显式 name 取元素：parse_launch 生成的名字是 nvv4l2h264enc0，
        # 用工厂名 get_by_name("nvv4l2h264enc") 会拿到 None，force-IDR 就成了空操作。
        self.encoder = self.pipeline.get_by_name("enc")
        self.appsink.connect("new-sample", self._on_sample)
        self.pipeline.set_state(Gst.State.PLAYING)
        self.get_logger().info("视频管线已启动 %dx%d@%d %s（输出 %dx%d）" % (
            self.width, self.height, self.fps, "HW" if self.use_hw else "SW",
            self.out_width, self.out_height))

    def _on_sample(self, sink) -> int:
        sample = sink.emit("pull-sample")
        if sample is None:
            return 0
        buf = sample.get_buffer()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if not ok:
            return 0
        try:
            raw = bytes(mapinfo.data)
        finally:
            buf.unmap(mapinfo)

        nals = _split_annexb(raw)
        if not nals:
            return 0

        key = False
        out = bytearray()
        for nal in nals:
            t = _nal_type(nal)
            if t == 7:
                self._sps = nal
            elif t == 8:
                self._pps = nal
            elif t == 5:
                key = True
            out += struct.pack(">I", len(nal)) + nal

        if self._sps and self._pps and not self._avcc:
            self._avcc = _build_avcc(self._sps, self._pps)
            self._codec = "avc1.%02X%02X%02X" % (self._sps[1], self._sps[2], self._sps[3])
            self.get_logger().info("编码参数 codec=%s sps=%dB pps=%dB"
                                   % (self._codec, len(self._sps), len(self._pps)))

        if key and self._force_idr.is_set():
            self._force_idr.clear()

        self._seq = (self._seq + 1) & 0xFFFFFFFF
        pts = int(buf.pts) if buf.pts != Gst.CLOCK_TIME_NONE else 0
        flags = FLAG_KEY if key else 0
        packet = VIDEO_HDR.pack(VIDEO_MAGIC, VIDEO_VERSION, flags, 0, self._seq, pts) + bytes(out)

        self._last_frame = time.monotonic()
        self._frames += 1
        self._bytes += len(packet)
        self._broadcast(packet)
        return 0

    def _broadcast(self, packet: bytes) -> None:
        loop = self._loop
        if loop is None or not self._viewers:
            return

        def push(q) -> None:
            # 实时优先：队列满时丢最旧的一帧，绝不把 QueueFull 抛到事件循环里刷日志
            try:
                q.put_nowait(packet)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    q.put_nowait(packet)
                except asyncio.QueueFull:
                    pass

        for q in list(self._viewers):
            try:
                loop.call_soon_threadsafe(push, q)
            except Exception:  # noqa: BLE001
                pass

    def _status_tick(self) -> None:
        now = time.monotonic()
        if self._fps_calc == 0.0:
            self._fps_calc = now          # 首次只记基准，避免 dt=0 永远不统计
        else:
            dt = now - self._fps_calc
            if dt >= 1.0:
                self._kbps = int(self._bytes * 8 / 1000.0 / dt)
                self._fps_now = int(self._frames / dt)
                self._frames = 0
                self._bytes = 0
                self._fps_calc = now

        fps = int(getattr(self, "_fps_now", 0))

        # 低帧率守卫：GMSL 链路失锁时会以 1fps 甚至 0.8fps 出帧，
        # 但 v4l2 协商仍是 30fps，且"最近一帧"始终很新 —— 单看 age 会误判正常。
        if (now - self._t_start) > self.fps_warmup_sec:
            if fps < self.min_fps:
                if self._low_fps_since == 0.0:
                    self._low_fps_since = now
                elif not self._degraded and (now - self._low_fps_since) >= self.fps_guard_sec:
                    self._degraded = True
                    self.get_logger().error(
                        "视频帧率 %.0f fps < %.0f，判定视频不可用（检查相机链路）"
                        % (fps, self.min_fps))
            else:
                self._low_fps_since = 0.0
                if self._degraded:
                    self._degraded = False
                    self.get_logger().info("视频帧率恢复 %d fps" % fps)

        msg = VideoStatus()
        msg.header.stamp = self.get_clock().now().to_msg()
        msg.fps = fps
        msg.bitrate_kbps = int(self._kbps)
        msg.age_ms = int(min(65535, (now - self._last_frame) * 1000)) if self._last_frame else 65535
        msg.clients = len(self._viewers)
        msg.streaming = bool(self._last_frame and (now - self._last_frame) < 1.0
                             and not self._degraded)
        self.pub_status.publish(msg)

    # ---------------- WebSocket ----------------
    def _ws_main(self) -> None:
        try:
            import websockets
        except ImportError:
            self.get_logger().error("缺少 websockets，视频通道不可用：pip3 install websockets")
            return
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

        async def handler(ws):
            q: asyncio.Queue = asyncio.Queue(maxsize=32)
            self._viewers.append(q)
            peer = getattr(ws, "remote_address", None)
            self.get_logger().info("客户端接入 %s" % (peer,))
            try:
                hello = {
                    "type": "hello",
                    "codec": self._codec or "avc1.42E01E",
                    "width": self.out_width,
                    "height": self.out_height,
                    "fps": self.fps,
                    "avcc": base64.b64encode(self._avcc).decode() if self._avcc else "",
                    "header": "VBIQ",
                }
                import json
                await ws.send(json.dumps(hello))
                # 新客户端需要立即拿到关键帧才能开始解码
                if self.encoder is not None:
                    try:
                        self.encoder.emit("force-IDR")
                        self._force_idr.set()
                    except Exception:  # noqa: BLE001
                        pass

                async def sender():
                    while True:
                        pkt = await q.get()
                        await ws.send(pkt)

                send_task = asyncio.create_task(sender())
                try:
                    async for raw in ws:
                        if isinstance(raw, str):
                            try:
                                import json as _json
                                msg = _json.loads(raw)
                                if msg.get("type") == "idr" and self.encoder is not None:
                                    try:
                                        self.encoder.emit("force-IDR")
                                        self._force_idr.set()
                                    except Exception:  # noqa: BLE001
                                        pass
                            except Exception:  # noqa: BLE001
                                pass
                finally:
                    send_task.cancel()
            finally:
                if q in self._viewers:
                    self._viewers.remove(q)
                self.get_logger().info("客户端断开 %s" % (peer,))

        async def serve():
            async with websockets.serve(handler, self.ws_host, self.ws_port,
                                        max_queue=4, compression=None):
                self.get_logger().info("视频服务 ws://%s:%d" % (self.ws_host, self.ws_port))
                await asyncio.Future()

        try:
            self._loop.run_until_complete(serve())
        except Exception as exc:  # noqa: BLE001
            if not self._stop.is_set():
                self.get_logger().error("WS 服务异常: %s" % exc)

    def destroy_node(self) -> bool:
        self._stop.set()
        if self.pipeline is not None:
            self.pipeline.set_state(Gst.State.NULL)
        return super().destroy_node()


def main(argv=None) -> None:
    rclpy.init(args=argv)
    node = VideoNode()
    executor = MultiThreadedExecutor(num_threads=2)
    executor.add_node(node)
    try:
        executor.spin()
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
