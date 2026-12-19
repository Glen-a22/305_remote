"""rd_ctrl_gw_node：控制通道网关（UDP 7000）。

只做协议层：收包 -> 鉴权 -> 序号检查 -> 解包 -> 发布 /rd/cmd_raw。
不做限幅、不做状态机（那是 rd_safety），也不发控制（那是 rd_can）。
同时负责应答探针（RTT 测量）与学习操作端地址（供遥测回传）。
"""

from __future__ import annotations

import socket
import threading
import time

import rclpy
from rclpy.node import Node
from rclpy.qos import HistoryPolicy, QoSProfile, ReliabilityPolicy

from std_msgs.msg import String

from rd_msgs.msg import RemoteCmd

from . import protocol
from .protocol import ProtocolError


class CtrlGwNode(Node):
    def __init__(self) -> None:
        super().__init__("rd_ctrl_gw_node")

        self.declare_parameter("bind_ip", "0.0.0.0")
        self.declare_parameter("control_port", 7000)
        self.declare_parameter("session_id", 1)
        self.declare_parameter("session_key", "CHANGE_ME")
        self.declare_parameter("allowed_src", [""])         # 空字符串 = 不限制
        self.declare_parameter("max_pps", 600)
        self.declare_parameter("max_pps_burst", 120)

        g = self.get_parameter
        self.bind_ip = g("bind_ip").value
        self.port = int(g("control_port").value)
        self.session_id = int(g("session_id").value)
        self.key = protocol.parse_key(g("session_key").value)
        self.allowed = [s for s in (g("allowed_src").value or []) if s]
        self.max_pps = max(1, int(g("max_pps").value))
        self.max_pps_burst = max(1, int(g("max_pps_burst").value))

        qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE,
                         history=HistoryPolicy.KEEP_LAST)
        self.pub_cmd = self.create_publisher(RemoteCmd, "/rd/cmd_raw", qos)
        self.pub_peer = self.create_publisher(String, "/rd/peer", qos)

        # IPv6 双栈：bind "::" 且 V6ONLY=0 可同时接受 IPv4/IPv6。
        # 直连 IPv6 场景下（双热点）这是必需的。
        fam = socket.AF_INET6 if ":" in self.bind_ip else socket.AF_INET
        self.sock = socket.socket(fam, socket.SOCK_DGRAM)
        # 刻意不设 SO_REUSEADDR：UDP 允许多个进程绑同一端口会导致"指令进旧实例"
        # 这种极难排查的问题。第二个实例应当直接 bind 失败。
        if fam == socket.AF_INET6:
            try:
                self.sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except OSError:
                pass
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
        except OSError:
            pass
        self.sock.bind((self.bind_ip, self.port))
        self.sock.settimeout(0.1)

        self._last_seq = -1
        self._peer = ""
        self._last_peer_pub = 0.0
        # 令牌桶：正常 50Hz 控制 + 10Hz 探针 + 3 份冗余约 160pps，
        # 600pps 上限 + 120 突发足够；不再用 1 秒滑窗误杀突发。
        self._tokens = float(self.max_pps_burst)
        self._last_refill = time.monotonic()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="udp-ctl", daemon=True)
        self._thread.start()

        self.stats = {"ok": 0, "auth": 0, "seq": 0, "src": 0, "rate": 0, "probe": 0}
        self.create_timer(10.0, self._log_stats)

        self.get_logger().info(
            "控制网关监听 %s:%d session=%d 白名单=%s"
            % (self.bind_ip, self.port, self.session_id, self.allowed or "不限"))
        if self.key == b"CHANGE_ME":
            self.get_logger().warning("正在使用默认密钥，上线前必须修改 session_key")

    # ---------------- UDP 主循环 ----------------
    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._handle(data, addr)
            except Exception as exc:  # noqa: BLE001
                self.get_logger().error("处理报文异常: %s" % exc, throttle_duration_sec=2.0)

    def _rate_ok(self) -> bool:
        now = time.monotonic()
        dt = now - self._last_refill
        if dt > 0:
            self._tokens = min(float(self.max_pps_burst),
                               self._tokens + dt * self.max_pps)
            self._last_refill = now
        if self._tokens < 1.0:
            self.stats["rate"] += 1
            return False
        self._tokens -= 1.0
        return True

    def _handle(self, data: bytes, addr) -> None:
        ip, port = addr[0], addr[1]
        if self.allowed and ip not in self.allowed:
            self.stats["src"] += 1
            return
        if not self._rate_ok():
            return

        # 探针（类型由头部决定，先粗判，避免用错解析器）
        if len(data) >= 24 and data[:2] == protocol.MAGIC and data[3] == protocol.TYPE_PROBE:
            try:
                session, _seq, pseq, t1 = protocol.unpack_probe(data, self.key)
            except ProtocolError as exc:
                self.stats["auth"] += 1
                self.get_logger().debug("探针丢弃: %s" % exc)
                return
            if self.session_id and session != self.session_id:
                self.stats["auth"] += 1
                return
            self.stats["probe"] += 1
            self._learn_peer(ip, port)
            t2 = int(time.monotonic() * 1000) & 0xFFFFFFFF
            ack = protocol.pack_probe_ack(session, _seq, pseq, t1, t2, self.key)
            try:
                self.sock.sendto(ack, addr)
            except OSError:
                pass
            return

        # 控制报文
        try:
            session, seq, frame = protocol.unpack_control(data, self.key)
        except ProtocolError as exc:
            self.stats["auth"] += 1
            self.get_logger().debug("控制丢弃: %s" % exc)
            return

        if self.session_id and session != self.session_id:
            self.stats["auth"] += 1
            return
        if seq <= self._last_seq:
            self.stats["seq"] += 1
            return
        self._last_seq = seq
        self.stats["ok"] += 1
        self._learn_peer(ip, port)

        msg = RemoteCmd()
        msg.header.stamp = self.get_clock().now().to_msg()
        msg.seq = int(seq)
        msg.t_send_ms = int(frame.t_ms)
        msg.recv_ms = int(time.monotonic() * 1000) & 0xFFFFFFFF
        msg.steer_cdeg = int(frame.steer_cdeg)
        msg.speed_mmps = int(frame.speed_mmps)
        msg.flags = int(frame.flags)
        msg.mode = int(frame.mode)
        msg.session_id = int(session)
        self.pub_cmd.publish(msg)

    def _learn_peer(self, ip: str, port: int) -> None:
        # 双栈 socket 下 IPv4 客户端会显示成 ::ffff:a.b.c.d，归一化回 a.b.c.d
        if ip.lower().startswith("::ffff:"):
            ip = ip[7:]
        peer = "%s:%d" % (ip, port)
        if peer != self._peer:
            self._peer = peer
            self.get_logger().info("操作端地址: %s" % peer)
        else:
            peer = self._peer
        now = time.monotonic()
        # 即使 peer 没变也要定期重发 /rd/peer：
        # telemetry 节点比 ctrl_gw 晚启动/重启时会错过一次性消息，导致遥测永久不发。
        if now - self._last_peer_pub < 1.0:
            return
        self._last_peer_pub = now
        out = String()
        out.data = peer
        self.pub_peer.publish(out)

    def _log_stats(self) -> None:
        self.get_logger().info(
            "控制通道 ok=%d probe=%d auth_fail=%d seq_drop=%d src_drop=%d rate_drop=%d"
            % (self.stats["ok"], self.stats["probe"], self.stats["auth"],
               self.stats["seq"], self.stats["src"], self.stats["rate"]))

    def destroy_node(self) -> bool:
        self._stop.set()
        try:
            self.sock.close()
        except Exception:  # noqa: BLE001
            pass
        return super().destroy_node()


def main(argv=None) -> None:
    rclpy.init(args=argv)
    node = CtrlGwNode()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
