"""rd_can_node：唯一直接读写底盘 CAN 的进程。

职责边界（刻意保持窄）：
  - 收到 /rd/vehicle_cmd 就按 tx_rate 周期性下发 0x001；
  - 超过 cmd_timeout 没有新指令，就下发零速（"不发送零速"是失控的常见根因）；
  - 读 0x010，解码后发布 /rd/vehicle_state；
  - 不做限幅、不做状态机——那是 rd_safety 的职责。

关于阻塞：CAN 读在独立线程里做非阻塞 recv，绝不在 ROS 定时器回调里
阻塞等待（现有 orin_cmd_node 正是因此在底盘静默时会整体冻死）。
"""

from __future__ import annotations

import threading
import time

import rclpy
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import HistoryPolicy, QoSProfile, ReliabilityPolicy

from rd_msgs.msg import VehicleCmd, VehicleState

from . import can_codec
from .can_io import open_interface


class CanNode(Node):
    def __init__(self) -> None:
        super().__init__("rd_can_node")

        self.declare_parameter("backend", "socketcan")          # socketcan | sim
        self.declare_parameter("ifname", "can0")
        self.declare_parameter("tx_rate_hz", 50.0)
        self.declare_parameter("cmd_timeout_ms", 300)
        self.declare_parameter("rx_accept_any_id", True)
        self.declare_parameter("rx_can_ids", [0x010, 0x002])
        self.declare_parameter("estop_inverted", True)
        self.declare_parameter("use_brake_frame", False)
        self.declare_parameter("publish_zero_on_timeout", True)

        p = self.get_parameter
        self.backend = p("backend").value
        self.ifname = p("ifname").value
        self.tx_rate = float(p("tx_rate_hz").value)
        self.cmd_timeout = float(p("cmd_timeout_ms").value) / 1000.0
        self.accept_any_id = bool(p("rx_accept_any_id").value)
        self.rx_ids = set(int(x) for x in p("rx_can_ids").value)
        self.estop_inverted = bool(p("estop_inverted").value)
        self.use_brake_frame = bool(p("use_brake_frame").value)
        self.publish_zero_on_timeout = bool(p("publish_zero_on_timeout").value)

        qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE,
                         history=HistoryPolicy.KEEP_LAST)
        self.pub_state = self.create_publisher(VehicleState, "/rd/vehicle_state", qos)
        self.create_subscription(VehicleCmd, "/rd/vehicle_cmd", self._on_cmd, qos)

        self.can = open_interface(self.backend, self.ifname)
        self.can.open()

        self._lock = threading.Lock()
        self._cmd: VehicleCmd | None = None
        self._cmd_stamp = 0.0
        self._last_tx_zero = False
        self._rx_age = 1e9
        self._last_status = None
        self._stop = threading.Event()

        self._rx_thread = threading.Thread(target=self._rx_loop, name="can-rx", daemon=True)
        self._rx_thread.start()

        self.create_timer(1.0 / max(1.0, self.tx_rate), self._tx_tick)
        self.create_timer(0.05, self._state_tick)

        self.get_logger().info(
            "rd_can_node 启动 backend=%s if=%s tx=%.0fHz estop_inverted=%s"
            % (self.backend, self.ifname, self.tx_rate, self.estop_inverted))
        if self.backend == "sim":
            self.get_logger().warning("!!! 仿真底盘模式，禁止用于实车 !!!")

    # ---------------- 下行 ----------------
    def _on_cmd(self, msg: VehicleCmd) -> None:
        with self._lock:
            self._cmd = msg
            self._cmd_stamp = time.monotonic()

    def _tx_tick(self) -> None:
        with self._lock:
            cmd = self._cmd
            age = time.monotonic() - self._cmd_stamp if cmd else 1e9

        if cmd is None or age > self.cmd_timeout:
            if not self.publish_zero_on_timeout:
                return
            if not self._last_tx_zero and cmd is not None:
                self.get_logger().warning(
                    "控制指令超时 %.0fms，下发零速" % (age * 1000.0))
            self._last_tx_zero = True
            self._send_zero()
            return

        self._last_tx_zero = False
        if cmd.estop:
            self._send_zero()
            return

        if self.use_brake_frame:
            level = 0xFF if cmd.brake >= 0xFF else int(cmd.brake)
            self._send(can_codec.encode_brake(level))   # 含 level=0 的释放帧
            if level > 0:
                return
        elif cmd.brake >= 0xFF:
            self._send(can_codec.encode_brake(0xFF))
            return

        self._send(can_codec.encode_motion(cmd.speed_mps, cmd.steer_rad * 180.0 / 3.141592653589793))

    def _send_zero(self) -> None:
        self._send(can_codec.encode_motion(0.0, 0.0))

    def _send(self, data: bytes) -> None:
        try:
            self.can.send(can_codec.CAN_ID_TX, data)
        except Exception as exc:  # noqa: BLE001
            self.get_logger().error("CAN 发送失败: %s" % exc, throttle_duration_sec=1.0)

    # ---------------- 上行 ----------------
    def _rx_loop(self) -> None:
        while not self._stop.is_set():
            try:
                item = self.can.recv(0.05)
            except Exception as exc:  # noqa: BLE001
                self.get_logger().error("CAN 接收异常: %s" % exc)
                time.sleep(0.1)
                continue
            if item is None:
                continue
            can_id, data = item
            if not self.accept_any_id and can_id not in self.rx_ids:
                continue
            status = can_codec.decode_status(can_id, data, self.estop_inverted)
            if status is None:
                continue
            self._publish_state(status)

    def _publish_state(self, status: can_codec.ChassisStatus) -> None:
        msg = VehicleState()
        msg.header.stamp = self.get_clock().now().to_msg()
        msg.header.frame_id = "base_link"
        msg.speed_mps = float(status.speed_mps)
        msg.steer_rad = float(status.steer_rad)
        msg.battery = int(status.battery)
        msg.flags = int(status.flags)
        msg.estop = bool(status.estop)
        msg.can_id = int(status.can_id)
        self._rx_age = 0.0
        self._last_status = status
        try:
            self.pub_state.publish(msg)
        except Exception:  # 关停阶段可能已失效
            pass

    def _state_tick(self) -> None:
        self._rx_age += 0.05

    # ---------------- 生命周期 ----------------
    def destroy_node(self) -> bool:
        self._stop.set()
        try:
            self.can.close()
        except Exception:  # noqa: BLE001
            pass
        return super().destroy_node()


def main(argv=None) -> None:
    rclpy.init(args=argv)
    node = CanNode()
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
