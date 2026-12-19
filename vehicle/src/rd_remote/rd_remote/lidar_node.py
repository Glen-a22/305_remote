"""rd_lidar_node：RoboSense 3D 点云 -> base_link 俯视二维点 -> WebSocket(8447)。

用途：把车周障碍物以等比例俯视图送到操作端 UI（雷达面板）。
不做分类、跟踪、建图，只做"过滤 + 降采样 + 编码 + 广播"。

处理流程
  1. 订阅 /rslidar_points（PointCloud2，BestEffort）
  2. 优先用 TF base_link<-rslidar 把点转到车体系（车端 TF 树开启时自动采用）；
     取不到 TF 时回退到参数外参 lidar_x/y/z（0.42, 0, 1.0）m
  3. 高度带过滤 z_base ∈ [z_min, z_max]（base_link 原点在地面，z 即离地高度）
  4. 水平距离过滤 r ∈ [min_range, range_m]
  5. 去掉车身框内的自反射点
  6. 0.1m 二维栅格降采样，每格保留最高 z 的点
  7. 超过 max_points 时按距离保留最近的
  8. int16 厘米量化，二进制 WS 广播

二进制帧（WS binary）
  8B 头: magic('L'=0x4C) ver flags rsvd count(u16 LE) rsvd2(u16 LE)
  每点 6B: x_cm(i16 LE) y_cm(i16 LE) z_cm(i16 LE)
连接后先发 hello（JSON 文本）
  {"type":"lidar_hello","version":1,"range_m":8.0,"rate_hz":10,"grid_m":0.1,
   "frame":"base_link","points":1234}
"""

from __future__ import annotations

import asyncio
import json
import math
import struct
import threading
import time
from typing import List, Optional, Tuple

import numpy as np
import rclpy
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import HistoryPolicy, QoSProfile, ReliabilityPolicy
from rclpy.time import Time
from sensor_msgs.msg import PointCloud2, PointField

try:  # tf2 可选：没有静态 TF 时退回参数
    import tf2_ros
    from tf2_ros import TransformException
except Exception:  # noqa: BLE001
    tf2_ros = None
    TransformException = Exception  # type: ignore

LIDAR_MAGIC = 0x4C
LIDAR_VERSION = 1
LIDAR_HDR = struct.Struct("<BBBBHH")  # magic, ver, flags, rsvd, count, rsvd2


def _quat_to_matrix(x: float, y: float, z: float, w: float) -> np.ndarray:
    n = x * x + y * y + z * z + w * w
    if n < 1e-12:
        return np.eye(3, dtype=np.float32)
    s = 2.0 / n
    return np.array([
        [1 - s * (y * y + z * z), s * (x * y - z * w), s * (x * z + y * w)],
        [s * (x * y + z * w), 1 - s * (x * x + z * z), s * (y * z - x * w)],
        [s * (x * z - y * w), s * (y * z + x * w), 1 - s * (x * x + y * y)],
    ], dtype=np.float32)


class LidarNode(Node):
    def __init__(self) -> None:
        super().__init__("rd_lidar_node")

        self.declare_parameter("topic", "/rslidar_points")
        self.declare_parameter("base_frame", "base_link")
        self.declare_parameter("frame_id", "rslidar")
        # 默认使用车端 TF 树（base_link<-rslidar）；TF 不可用时回退到下方外参。
        self.declare_parameter("use_tf", True)
        # 雷达 y 轴与车体相反时置 true（RoboSense 标准为 x 前 y 左 z 上）
        self.declare_parameter("flip_y", False)
        # TF 不可用时的回退外参：rslidar 原点在 base_link（后轴中点地面投影）下的位置（m）。
        # 与车端标定/TF 一致：x=0.42m（后轴中心正前方），y=0，z=1.0m。
        self.declare_parameter("lidar_x", 0.42)
        self.declare_parameter("lidar_y", 0.0)
        self.declare_parameter("lidar_z", 1.0)

        self.declare_parameter("range_m", 8.0)       # 水平最大距离
        self.declare_parameter("min_range_m", 0.2)   # 最小距离（去自反射/近噪）
        self.declare_parameter("z_min", -0.30)       # 离地高度下限（m）
        self.declare_parameter("z_max", 1.50)        # 离地高度上限（m）：整车约1.1m，留0.4m余量
        self.declare_parameter("grid_m", 0.10)       # 二维栅格边长（m）
        self.declare_parameter("max_points", 1500)   # 单帧最大点数
        self.declare_parameter("exclude_car", True)
        self.declare_parameter("car_length", 1.44)
        self.declare_parameter("car_width", 0.88)
        self.declare_parameter("rear_overhang", 0.31)
        self.declare_parameter("car_margin", 0.05)

        self.declare_parameter("ws_host", "0.0.0.0")
        self.declare_parameter("ws_port", 8447)
        self.declare_parameter("status_period_s", 5.0)

        g = self.get_parameter
        self.topic = str(g("topic").value)
        self.base_frame = str(g("base_frame").value)
        self.frame_id = str(g("frame_id").value)
        self.use_tf = bool(g("use_tf").value)
        self.flip_y = bool(g("flip_y").value)
        self.lidar_xyz = np.array([float(g("lidar_x").value),
                                   float(g("lidar_y").value),
                                   float(g("lidar_z").value)], dtype=np.float32)
        self.range_m = float(g("range_m").value)
        self.min_range_m = float(g("min_range_m").value)
        self.z_min = float(g("z_min").value)
        self.z_max = float(g("z_max").value)
        self.grid_m = max(0.02, float(g("grid_m").value))
        self.max_points = max(1, int(g("max_points").value))
        self.exclude_car = bool(g("exclude_car").value)
        self.car_length = float(g("car_length").value)
        self.car_width = float(g("car_width").value)
        self.rear_overhang = float(g("rear_overhang").value)
        self.car_margin = float(g("car_margin").value)
        self.ws_host = str(g("ws_host").value)
        self.ws_port = int(g("ws_port").value)
        self.status_period_s = max(1.0, float(g("status_period_s").value))

        # 车身框（base_link 坐标）：后轴为原点，前悬 = 车长 - 后悬
        half_w = self.car_width / 2.0 + self.car_margin
        self.car_x_min = -self.rear_overhang - self.car_margin
        self.car_x_max = self.car_length - self.rear_overhang + self.car_margin
        self.car_y_min = -half_w
        self.car_y_max = half_w

        # TF
        self._tf_buffer = None
        self._tf_listener = None
        self._tf_logged = False
        self._tf_used_logged = False
        if self.use_tf and tf2_ros is not None:
            try:
                self._tf_buffer = tf2_ros.Buffer()
                self._tf_listener = tf2_ros.TransformListener(self._tf_buffer, self)
            except Exception as exc:  # noqa: BLE001
                self.get_logger().warning("TF 初始化失败，改用参数外参: %s" % exc)
                self._tf_buffer = None

        # WS / 统计
        self._viewers: List[asyncio.Queue] = []
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._server = None
        self._stop = threading.Event()
        self._seq = 0
        self._last_n = 0
        self._last_frame = 0.0
        self._frames = 0
        self._bytes = 0
        self._fps = 0.0
        self._kbps = 0.0
        self._stat_t = time.monotonic()
        self._last_warn = 0.0
        self._bad_data_logged = False
        self._started = time.monotonic()

        qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT,
                         history=HistoryPolicy.KEEP_LAST)
        self.sub = self.create_subscription(PointCloud2, self.topic, self._on_cloud, qos)
        self.create_timer(min(1.0, self.status_period_s), self._status_tick)

        self._ws_thread = threading.Thread(target=self._ws_main, name="lidar-ws", daemon=True)
        self._ws_thread.start()
        self.get_logger().info(
            "rd_lidar 已启动: %s -> ws://%s:%d（range=%.1fm grid=%.2fm z=[%.2f,%.2f]，"
            "安装外参 base_link<-%s=(%.3f, %.3f, %.3f)m，use_tf=%s）"
            % (self.topic, self.ws_host, self.ws_port, self.range_m, self.grid_m,
               self.z_min, self.z_max, self.frame_id, self.lidar_xyz[0],
               self.lidar_xyz[1], self.lidar_xyz[2], self.use_tf))

    # ---------------- 点云解析 ----------------
    def _cloud_xyz(self, msg: PointCloud2) -> Optional[Tuple[np.ndarray, np.ndarray, np.ndarray]]:
        if msg.point_step <= 0 or not msg.data:
            return None
        if len(msg.data) % msg.point_step != 0 or len(msg.data) < msg.width * msg.point_step:
            if not self._bad_data_logged:
                self._bad_data_logged = True
                self.get_logger().warning(
                    "点云数据长度异常：len=%d point_step=%d width=%d，已丢弃该帧"
                    % (len(msg.data), msg.point_step, msg.width))
            return None
        fields = {f.name: f for f in msg.fields}
        if not all(k in fields for k in ("x", "y", "z")):
            return None
        endian = ">" if msg.is_bigendian else "<"
        dt = {PointField.FLOAT32: endian + "f4", PointField.FLOAT64: endian + "f8"}
        try:
            formats = [dt[fields[k].datatype] for k in ("x", "y", "z")]
        except KeyError:
            return None
        dtype = np.dtype({
            "names": ["x", "y", "z"],
            "formats": formats,
            "offsets": [fields["x"].offset, fields["y"].offset, fields["z"].offset],
            "itemsize": msg.point_step,
        })
        try:
            arr = np.frombuffer(msg.data, dtype=dtype)
        except (TypeError, ValueError):
            return None
        # astype 复制一份，避免 frombuffer 的只读视图引用整包数据
        return (arr["x"].astype(np.float32), arr["y"].astype(np.float32),
                arr["z"].astype(np.float32))

    def _transform(self) -> Tuple[Optional[np.ndarray], np.ndarray]:
        if self._tf_buffer is not None:
            try:
                tf = self._tf_buffer.lookup_transform(
                    self.base_frame, self.frame_id, Time())
                tr = tf.transform.translation
                q = tf.transform.rotation
                R = _quat_to_matrix(q.x, q.y, q.z, q.w)
                t = np.array([tr.x, tr.y, tr.z], dtype=np.float32)
                if not self._tf_used_logged:
                    self._tf_used_logged = True
                    self.get_logger().info(
                        "rd_lidar 使用 TF %s<-%s 平移 (%.3f, %.3f, %.3f)m"
                        % (self.base_frame, self.frame_id, tr.x, tr.y, tr.z))
                return R, t
            except TransformException:
                if not self._tf_logged:
                    self._tf_logged = True
                    self.get_logger().warning(
                        "未收到 %s<-%s 的 TF，暂时使用参数外参 (%.2f, %.2f, %.2f)"
                        % (self.base_frame, self.frame_id, *self.lidar_xyz))
            except Exception:  # noqa: BLE001
                pass
        return None, self.lidar_xyz

    # ---------------- 主处理 ----------------
    def _on_cloud(self, msg: PointCloud2) -> None:
        xyz = self._cloud_xyz(msg)
        if xyz is None:
            return
        x, y, z = xyz
        R, t = self._transform()
        if R is not None:
            # p_base = R * p_lidar + t
            x, y, z = (
                R[0, 0] * x + R[0, 1] * y + R[0, 2] * z + t[0],
                R[1, 0] * x + R[1, 1] * y + R[1, 2] * z + t[1],
                R[2, 0] * x + R[2, 1] * y + R[2, 2] * z + t[2],
            )
        else:
            x = x + t[0]
            y = y + t[1]
            z = z + t[2]
        if self.flip_y:
            y = -y

        r2 = x * x + y * y
        with np.errstate(invalid="ignore"):
            mask = (np.isfinite(x) & np.isfinite(y) & np.isfinite(z)
                    & (z >= self.z_min) & (z <= self.z_max)
                    & (r2 >= self.min_range_m ** 2) & (r2 <= self.range_m ** 2))
        if self.exclude_car:
            mask &= ~((x >= self.car_x_min) & (x <= self.car_x_max)
                      & (y >= self.car_y_min) & (y <= self.car_y_max))
        if not mask.any():
            return
        x = x[mask]
        y = y[mask]
        z = z[mask]
        r2 = r2[mask]

        # 0.1m 栅格：每格保留最高 z
        ix = np.floor(x / self.grid_m).astype(np.int64)
        iy = np.floor(y / self.grid_m).astype(np.int64)
        key = (ix << 32) ^ (iy & 0xFFFFFFFF)
        order = np.lexsort((z, key))       # 先按格子，再按 z 升序
        ks = key[order]
        last = np.empty(ks.shape[0], dtype=bool)
        last[-1] = True
        last[:-1] = ks[1:] != ks[:-1]      # 每格最后一个 = 最高 z
        idx = order[last]

        x = x[idx]
        y = y[idx]
        z = z[idx]
        r2 = r2[idx]
        if x.shape[0] > self.max_points:
            keep = np.argpartition(r2, self.max_points)[: self.max_points]
            x = x[keep]
            y = y[keep]
            z = z[keep]

        n = int(x.shape[0])
        if n == 0:
            return
        payload = np.empty((n, 3), dtype="<i2")
        payload[:, 0] = np.clip(np.rint(x * 100.0), -32768, 32767)
        payload[:, 1] = np.clip(np.rint(y * 100.0), -32768, 32767)
        payload[:, 2] = np.clip(np.rint(z * 100.0), -32768, 32767)

        self._seq = (self._seq + 1) & 0xFFFFFFFF
        packet = LIDAR_HDR.pack(LIDAR_MAGIC, LIDAR_VERSION, 0, 0, n, 0) + payload.tobytes()
        self._last_n = n
        self._last_frame = time.monotonic()
        self._frames += 1
        self._bytes += len(packet)
        self._broadcast(packet)

    # ---------------- 广播 ----------------
    def _push(self, q: asyncio.Queue, packet: bytes) -> None:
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

    def _broadcast(self, packet: bytes) -> None:
        loop = self._loop
        if loop is None or not self._viewers:
            return
        for q in list(self._viewers):
            try:
                loop.call_soon_threadsafe(self._push, q, packet)
            except Exception:  # noqa: BLE001
                pass

    def _status_tick(self) -> None:
        now = time.monotonic()
        dt = now - self._stat_t
        if dt >= self.status_period_s:
            self._fps = self._frames / dt
            self._kbps = self._bytes * 8 / 1000.0 / dt
            self._frames = 0
            self._bytes = 0
            self._stat_t = now
            if self._last_frame > 0:
                age = now - self._last_frame
                self.get_logger().debug(
                    "LiDAR %.1f fps %.1f kbps %d pts age=%.0fms clients=%d"
                    % (self._fps, self._kbps, self._last_n, age * 1000.0,
                       len(self._viewers)))
        if self._last_frame == 0.0 and now - self._started > 8.0:
            if now - self._last_warn > 15.0:
                self._last_warn = now
                self.get_logger().warning(
                    "尚未收到 %s 的点云：检查雷达供电/网口 LINK、rslidar_sdk 驱动是否在跑"
                    % self.topic)

    # ---------------- WebSocket ----------------
    def _ws_main(self) -> None:
        try:
            import websockets
        except ImportError:
            self.get_logger().error("缺少 websockets：pip3 install websockets")
            return
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

        async def handler(ws):
            q: asyncio.Queue = asyncio.Queue(maxsize=4)
            self._viewers.append(q)
            peer = getattr(ws, "remote_address", None)
            self.get_logger().info("雷达客户端接入 %s" % (peer,))
            try:
                hello = {
                    "type": "lidar_hello",
                    "version": LIDAR_VERSION,
                    "range_m": self.range_m,
                    "grid_m": self.grid_m,
                    "frame": self.base_frame,
                    "rate_hz": 10,
                    "points": self._last_n,
                }
                await ws.send(json.dumps(hello))

                async def sender():
                    while True:
                        packet = await q.get()
                        await ws.send(packet)

                task = asyncio.create_task(sender())
                try:
                    async for _raw in ws:
                        pass
                finally:
                    task.cancel()
            except Exception:  # noqa: BLE001
                pass
            finally:
                if q in self._viewers:
                    self._viewers.remove(q)
                self.get_logger().info("雷达客户端断开 %s" % (peer,))

        async def serve():
            async with websockets.serve(handler, self.ws_host, self.ws_port,
                                        max_queue=4, compression=None) as server:
                self._server = server
                self.get_logger().info("雷达服务 ws://%s:%d" % (self.ws_host, self.ws_port))
                await asyncio.Future()

        try:
            self._loop.run_until_complete(serve())
        except Exception as exc:  # noqa: BLE001
            if not self._stop.is_set():
                self.get_logger().error("雷达 WS 服务异常: %s" % exc)

    def destroy_node(self) -> bool:
        self._stop.set()
        loop, server = self._loop, self._server
        if loop is not None and server is not None:
            try:
                loop.call_soon_threadsafe(server.close)
            except Exception:  # noqa: BLE001
                pass
        return super().destroy_node()


def main(argv=None) -> None:
    rclpy.init(args=argv)
    node = LidarNode()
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
