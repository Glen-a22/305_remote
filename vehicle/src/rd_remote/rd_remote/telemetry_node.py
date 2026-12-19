"""rd_telemetry_node：遥测回传（UDP 7001）。

数据源：/rd/status（安全层）、/rd/vehicle_state（CAN 回读）、/rd/video_status。
目的地：由 /rd/peer 学到的操作端地址。
"""

from __future__ import annotations

import socket
import time
from collections import deque

import rclpy
from rclpy.node import Node
from rclpy.qos import HistoryPolicy, QoSProfile, ReliabilityPolicy

from std_msgs.msg import String

from rd_msgs.msg import RdStatus, RemoteCmd, VehicleState, VideoStatus

from . import protocol


class TelemetryNode(Node):
    def __init__(self) -> None:
        super().__init__("rd_telemetry_node")

        self.declare_parameter("session_id", 1)
        self.declare_parameter("session_key", "CHANGE_ME")
        self.declare_parameter("telemetry_port", 7001)
        self.declare_parameter("rate_hz", 20.0)
        self.declare_parameter("reply_to_source_port", False)

        g = self.get_parameter
        self.session_id = int(g("session_id").value)
        self.key = protocol.parse_key(g("session_key").value)
        self.tel_port = int(g("telemetry_port").value)
        self.rate = float(g("rate_hz").value)
        self.reply_to_source = bool(g("reply_to_source_port").value)

        qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE,
                         history=HistoryPolicy.KEEP_LAST)
        self.create_subscription(RdStatus, "/rd/status", self._on_status, qos)
        self.create_subscription(VehicleState, "/rd/vehicle_state", self._on_state, qos)
        self.create_subscription(VideoStatus, "/rd/video_status", self._on_video, qos)
        self.create_subscription(String, "/rd/peer", self._on_peer, qos)
        self.create_subscription(RemoteCmd, "/rd/cmd_raw", self._on_cmd, qos)

        # 发送 socket 按对端地址族动态创建：IPv4(ZeroTier) 或 IPv6(双热点直连)
        self.sock = None
        self._sock_fam = None

        self._peer_ip = ""
        self._peer_port = 0
        self.seq = 0
        self.st: RdStatus | None = None
        self.vs: VehicleState | None = None
        self.vid: VideoStatus | None = None
        self.loss_permille = 0
        self._last_cmd_seq = -1
        self._expected = 0
        self._received = 0
        self._win_events: deque[tuple[float, int]] = deque()
        self._last_cmd_at = 0.0
        self.loss_win_permille = 0
        self._cpu_prev = self._cpu_snapshot()

        self.create_timer(1.0 / max(1.0, self.rate), self._send)
        self.get_logger().info("遥测端口 udp/%d rate=%.0fHz" % (self.tel_port, self.rate))

    # ---------------- 订阅 ----------------
    def _on_status(self, msg: RdStatus) -> None:
        self.st = msg

    def _on_state(self, msg: VehicleState) -> None:
        self.vs = msg

    def _on_video(self, msg: VideoStatus) -> None:
        self.vid = msg

    def _on_peer(self, msg: String) -> None:
        try:
            ip, port = msg.data.rsplit(":", 1)
            self._peer_ip = ip
            self._peer_port = int(port)
        except ValueError:
            self.get_logger().warning("非法 peer 字符串: %s" % msg.data)

    def _on_cmd(self, msg: RemoteCmd) -> None:
        now = time.monotonic()
        seq = int(msg.seq)
        delta = seq - self._last_cmd_seq
        if self._last_cmd_seq < 0 or delta <= 0 or delta > 5000:
            # 新会话/客户端重启/异常跳变：重建基线，否则丢包率会永久卡在 999‰
            self._expected = 1
            self._received = 1
            self._win_events.clear()
            win_delta = 1
        else:
            self._expected += delta
            self._received += 1
            win_delta = delta
        self._win_events.append((now, max(1, win_delta)))
        self._last_cmd_at = now
        self._last_cmd_seq = seq
        if self._expected > 0:
            lost = max(0, self._expected - self._received)
            self.loss_permille = int(min(1000, lost * 1000 / self._expected))

    # ---------------- 发送 ----------------
    def _cpu_snapshot(self):
        try:
            with open("/proc/stat", "r", encoding="ascii") as fh:
                parts = fh.readline().split()
            idle = float(parts[4])
            total = sum(float(x) for x in parts[1:])
            return total, idle
        except Exception:  # noqa: BLE001
            return (0.0, 0.0)

    def _cpu_pct(self) -> int:
        total, idle = self._cpu_snapshot()
        d_total = total - self._cpu_prev[0]
        d_idle = idle - self._cpu_prev[1]
        self._cpu_prev = (total, idle)
        if d_total <= 0:
            return 0
        return int(max(0.0, min(100.0, 100.0 * (1.0 - d_idle / d_total))))

    def _send(self) -> None:
        if not self._peer_ip:
            return
        st = self.st
        vs = self.vs
        vid = self.vid

        now = time.monotonic()
        cutoff = now - 5.0
        while self._win_events and self._win_events[0][0] < cutoff:
            self._win_events.popleft()
        expected_win = sum(d for _, d in self._win_events)
        received_win = len(self._win_events)
        if expected_win > 0:
            self.loss_win_permille = int(max(
                0, min(1000, (expected_win - received_win) * 1000.0 / expected_win)))
        elif self._last_cmd_at and now - self._last_cmd_at > 1.0:
            self.loss_win_permille = 1000
        else:
            self.loss_win_permille = 0

        speed_mmps = int((vs.speed_mps if vs else 0.0) * 1000.0)
        steer_cdeg = int((vs.steer_rad if vs else 0.0) * 18000.0 / 3.141592653589793)
        rec = protocol.TelRecord(
            t_ms=int(time.monotonic() * 1000) & 0xFFFFFFFF,
            speed_mmps=max(-32768, min(32767, speed_mmps)),
            steer_cdeg=max(-32768, min(32767, steer_cdeg)),
            battery=int(vs.battery) if vs else 0,
            state=int(st.state) if st else 0,
            fault_bits=int(st.fault_bits) if st else 0,
            can_age_ms=int(st.can_age_ms) if st else 65535,
            rtt_ms=0,
            loss_permille=int(self.loss_permille),
            fps=int(vid.fps) if vid else 0,
            cpu_pct=self._cpu_pct(),
            loss_win_permille=int(self.loss_win_permille),
        )
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        try:
            pkt = protocol.pack_telemetry(self.session_id, self.seq, rec, self.key)
        except Exception as exc:  # noqa: BLE001
            self.get_logger().error("组包失败: %s" % exc)
            return

        port = self._peer_port if self.reply_to_source and self._peer_port else self.tel_port
        fam = socket.AF_INET6 if ":" in self._peer_ip else socket.AF_INET
        if self.sock is None or self._sock_fam != fam:
            try:
                if self.sock is not None:
                    self.sock.close()
            except OSError:
                pass
            self.sock = socket.socket(fam, socket.SOCK_DGRAM)
            try:
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 512 * 1024)
            except OSError:
                pass
            self._sock_fam = fam
            self.get_logger().info("遥测发送切换到 %s 目标 %s"
                                   % ("IPv6" if fam == socket.AF_INET6 else "IPv4", self._peer_ip))
        try:
            self.sock.sendto(pkt, (self._peer_ip, port))
        except OSError as exc:
            self.get_logger().warning("遥测发送失败 %s:%d %s" % (self._peer_ip, port, exc),
                                      throttle_duration_sec=2.0)

    def destroy_node(self) -> bool:
        try:
            if self.sock is not None:
                self.sock.close()
        except Exception:  # noqa: BLE001
            pass
        return super().destroy_node()


def main(argv=None) -> None:
    rclpy.init(args=argv)
    node = TelemetryNode()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
