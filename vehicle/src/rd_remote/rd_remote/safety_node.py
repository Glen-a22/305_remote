"""rd_safety_node：状态机 + 看门狗 + 限幅 + 仲裁。

设计要点
--------
1. 它是 /rd/vehicle_cmd 的唯一发布者；can_node 只认这一个来源。
2. 先判安全，再算控制：看门狗/急停判定必须在生成指令之前完成。
3. 断链、失明、底盘失联都收敛到"零速"，而不是"保持最后指令"。
4. 状态机迁移全部打日志，便于事后复盘。
"""

from __future__ import annotations

import math
import time

import rclpy
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import HistoryPolicy, QoSProfile, ReliabilityPolicy
from std_srvs.srv import Trigger

from rd_msgs.msg import RdStatus, RemoteCmd, VehicleCmd, VehicleState, VideoStatus

from .protocol import (
    ST_ARMED, ST_FAULT, ST_IDLE, ST_REMOTE, ST_STOPPING, ST_AUTO,
    STATE_NAMES,
    F_ARM_REQ, F_BRAKE, F_DEADMAN, F_DISARM_REQ, F_ESTOP_REQ, F_REVERSE,
    FAULT_CAN_TIMEOUT, FAULT_CTRL_LOST, FAULT_ESTOP_HW, FAULT_ESTOP_SW,
    FAULT_LOW_BATTERY, FAULT_OVERSPEED, FAULT_VIDEO_LOST,
    fault_text,
)

D2R = math.pi / 180.0


def _qos(depth: int = 1) -> QoSProfile:
    return QoSProfile(depth=depth, reliability=ReliabilityPolicy.RELIABLE,
                      history=HistoryPolicy.KEEP_LAST)


class SafetyNode(Node):
    def __init__(self) -> None:
        super().__init__("rd_safety_node")

        # ---- 限幅参数 ----
        self.declare_parameter("max_speed_remote", 1.2)      # m/s
        self.declare_parameter("max_speed_auto", 0.8)
        self.declare_parameter("max_accel", 0.8)             # m/s^2
        self.declare_parameter("max_decel", 1.2)
        self.declare_parameter("max_decel_estop", 2.0)
        self.declare_parameter("max_steer_deg", 30.0)
        self.declare_parameter("max_steer_rate_dps", 40.0)
        self.declare_parameter("reverse_speed_limit", 0.4)
        self.declare_parameter("low_battery_warn", 20)
        self.declare_parameter("low_battery_stop", 10)
        self.declare_parameter("low_battery_speed", 0.5)

        # ---- 看门狗参数 ----
        self.declare_parameter("ctrl_timeout_ramp_ms", 200)
        self.declare_parameter("ctrl_timeout_stop_ms", 500)
        self.declare_parameter("video_timeout_ms", 400)
        self.declare_parameter("can_timeout_ms", 300)
        self.declare_parameter("arm_hold_ms", 500)
        self.declare_parameter("require_video", False)
        self.declare_parameter("require_deadman", True)
        self.declare_parameter("allow_arm_without_session", True)

        g = self.get_parameter
        self.max_speed_remote = float(g("max_speed_remote").value)
        self.max_speed_auto = float(g("max_speed_auto").value)
        self.max_accel = float(g("max_accel").value)
        self.max_decel = float(g("max_decel").value)
        self.max_decel_estop = float(g("max_decel_estop").value)
        self.max_steer_deg = float(g("max_steer_deg").value)
        self.max_steer_rate = float(g("max_steer_rate_dps").value) * D2R
        self.reverse_limit = float(g("reverse_speed_limit").value)
        self.low_batt_warn = int(g("low_battery_warn").value)
        self.low_batt_stop = int(g("low_battery_stop").value)
        self.low_batt_speed = float(g("low_battery_speed").value)
        self.ctrl_ramp = float(g("ctrl_timeout_ramp_ms").value) / 1000.0
        self.ctrl_stop = float(g("ctrl_timeout_stop_ms").value) / 1000.0
        self.video_timeout = float(g("video_timeout_ms").value) / 1000.0
        self.can_timeout = float(g("can_timeout_ms").value) / 1000.0
        self.arm_hold = float(g("arm_hold_ms").value) / 1000.0
        self.require_video = bool(g("require_video").value)
        self.require_deadman = bool(g("require_deadman").value)

        # ---- 状态 ----
        self.state = ST_IDLE
        self.fault_bits = 0
        self.latched_faults = 0
        self.out_speed = 0.0
        self.out_steer = 0.0
        self.target_speed = 0.0
        self.target_steer = 0.0
        self.brake_cmd = 0

        # 启动宽限期：首帧到达前不判超时，否则会在订阅发现完成前误报 CAN_TIMEOUT
        self._t_cmd = time.monotonic()
        self._t_can = time.monotonic()
        self._t_video = time.monotonic()
        self._t_arm_req = 0.0
        self._tick_prev = time.monotonic()

        self.cmd: RemoteCmd | None = None
        self.vss: VehicleState | None = None
        self.video_ok = False

        self.rx_ok = 0
        self.rx_drop_auth = 0
        self.rx_drop_seq = 0
        self.rx_drop_src = 0

        self.pub_cmd = self.create_publisher(VehicleCmd, "/rd/vehicle_cmd", _qos(1))
        self.pub_status = self.create_publisher(RdStatus, "/rd/status", _qos(1))
        self.create_subscription(RemoteCmd, "/rd/cmd_raw", self._on_cmd, _qos(1))
        self.create_subscription(VehicleState, "/rd/vehicle_state", self._on_state, _qos(1))
        self.create_subscription(VideoStatus, "/rd/video_status", self._on_video, _qos(1))
        self.create_service(Trigger, "/rd/reset", self._on_reset)

        self.create_timer(0.02, self._tick)     # 50 Hz 控制
        self.create_timer(0.05, self._status_tick)  # 20 Hz 状态

        self.get_logger().info(
            "rd_safety_node 启动 max_v=%.2f m/s max_steer=%.1f deg require_video=%s"
            % (self.max_speed_remote, self.max_steer_deg, self.require_video))

    # ---------------- 输入 ----------------
    def _on_cmd(self, msg: RemoteCmd) -> None:
        self.cmd = msg
        self._t_cmd = time.monotonic()
        self.rx_ok += 1

    def _on_state(self, msg: VehicleState) -> None:
        self.vss = msg
        self._t_can = time.monotonic()
        if msg.estop and not (self.latched_faults & FAULT_ESTOP_HW):
            self.get_logger().error("检测到底盘急停（CAN flags=0x%02X）" % msg.flags)
            self.latched_faults |= FAULT_ESTOP_HW

    def _on_video(self, msg: VideoStatus) -> None:
        if msg.streaming:
            self._t_video = time.monotonic()
            self.video_ok = True

    def _on_reset(self, _req, res):
        if self.latched_faults:
            self.get_logger().warning("故障复位：清 0x%04X (%s)"
                                      % (self.latched_faults, fault_text(self.latched_faults)))
        self.latched_faults = 0
        self.fault_bits = 0
        self.state = ST_IDLE
        res.success = True
        res.message = "faults cleared, state=IDLE"
        return res

    # ---------------- 主循环 ----------------
    def _tick(self) -> None:
        now = time.monotonic()
        dt = max(1e-3, min(0.2, now - self._tick_prev))
        self._tick_prev = now

        cmd_age = now - self._t_cmd
        can_age = now - self._t_can
        video_age = now - self._t_video if self._t_video else 1e9

        # ---------- 1) 安全判定（先于控制） ----------
        if can_age > self.can_timeout:
            self.latched_faults |= FAULT_CAN_TIMEOUT
        else:
            # CAN 恢复后自动解除 CAN_TIMEOUT 锁存（其他故障仍保留，需 /rd/reset）
            self.latched_faults &= ~FAULT_CAN_TIMEOUT
        # 瞬时故障位每周期重算，避免"一次超时永久显示故障"
        transient = 0
        if cmd_age > self.ctrl_stop:
            transient |= FAULT_CTRL_LOST
        if self.require_video and video_age > self.video_timeout:
            transient |= FAULT_VIDEO_LOST
        if self.vss is not None and abs(self.vss.speed_mps) > self.max_speed_remote * 1.1:
            transient |= FAULT_OVERSPEED
        if self.vss is not None and 0 < self.vss.battery <= self.low_batt_stop:
            transient |= FAULT_LOW_BATTERY
        self.fault_bits = transient

        if self.state == ST_FAULT and not self.latched_faults:
            self._transition(ST_IDLE, "CAN 恢复，自动解除 CAN_TIMEOUT")

        fatal = self.latched_faults
        if fatal and self.state != ST_FAULT:
            self._transition(ST_FAULT, "latched fault 0x%04X (%s)"
                             % (fatal, fault_text(fatal)))

        if self.state == ST_FAULT:
            self._ramp_to_zero(dt, self.max_decel_estop)
            self._publish(dt)
            return

        # 视频失明：主动停车（不依赖操作员）
        if self.require_video and video_age > self.video_timeout and self.state == ST_REMOTE:
            self._transition(ST_STOPPING, "视频中断 %.0fms" % (video_age * 1000))

        # ---------- 2) 状态机 ----------
        flags = int(self.cmd.flags) if (self.cmd and cmd_age < self.ctrl_stop) else 0

        # 急停优先级最高：任何状态下收到软急停都锁存，不依赖是否已接管
        if (flags & F_ESTOP_REQ) and self.state != ST_FAULT:
            self.latched_faults |= FAULT_ESTOP_SW
            self._transition(ST_FAULT, "操作端软急停")
            self._ramp_to_zero(dt, self.max_decel_estop)
            self._publish(dt)
            return

        if self.state == ST_IDLE:
            if flags & F_ARM_REQ and self._can_arm(can_age, video_age):
                self._transition(ST_ARMED, "收到 arm 请求")
                self._t_arm_req = now

        elif self.state == ST_ARMED:
            if not (flags & F_ARM_REQ):
                self._transition(ST_IDLE, "arm 请求释放")
            elif now - self._t_arm_req >= self.arm_hold:
                if not self.require_deadman or (flags & F_DEADMAN):
                    self._transition(ST_REMOTE, "deadman 按住，接管生效")

        elif self.state == ST_REMOTE:
            if flags & F_DISARM_REQ:
                self._transition(ST_STOPPING, "操作端主动退出")
            elif cmd_age > self.ctrl_stop:
                self._transition(ST_STOPPING, "控制断链 %.0fms" % (cmd_age * 1000))
            elif self.require_deadman and not (flags & F_DEADMAN):
                self._transition(ST_STOPPING, "deadman 释放")

        elif self.state == ST_STOPPING:
            if abs(self.out_speed) < 0.02 and abs(self.out_steer) < 0.01:
                if cmd_age < self.ctrl_ramp and (flags & F_ARM_REQ):
                    self._transition(ST_ARMED, "重新 arm")
                elif not (flags & F_DEADMAN):
                    self._transition(ST_IDLE, "已停稳")

        # ---------- 3) 计算目标 ----------
        self._compute_target(flags, cmd_age)
        self._apply_limits(dt)
        self._publish(dt)

    def _can_arm(self, can_age: float, video_age: float) -> bool:
        if self.latched_faults:
            return False
        if can_age > self.can_timeout:
            return False
        if self.require_video and video_age > self.video_timeout:
            return False
        if self.vss is not None and self.vss.estop:
            return False
        if abs(self.out_speed) > 0.05:
            return False
        return True

    def _compute_target(self, flags: int, cmd_age: float) -> None:
        if self.state != ST_REMOTE or self.cmd is None:
            self.target_speed = 0.0
            self.target_steer = 0.0
            self.brake_cmd = 0
            return

        if cmd_age > self.ctrl_ramp:
            # 200ms 未更新：以常规减速度收敛到 0，但保留转角（便于操作员纠正）
            self.target_speed = 0.0
            return

        cmd = self.cmd
        cap = self.max_speed_remote
        batt = self.vss.battery if self.vss else 100
        if 0 < batt <= self.low_batt_warn:
            cap = min(cap, self.low_batt_speed)

        speed = cmd.speed_mmps / 1000.0
        if not (flags & F_REVERSE):
            speed = max(0.0, speed)
        else:
            speed = max(-self.reverse_limit, min(0.0, speed))

        if flags & F_BRAKE:
            self.target_speed = 0.0
            self.brake_cmd = 5
        else:
            self.target_speed = max(-self.reverse_limit, min(cap, speed))
            self.brake_cmd = 0

        self.target_steer = max(-self.max_steer_deg * D2R,
                                min(self.max_steer_deg * D2R,
                                    cmd.steer_cdeg * 0.01 * D2R))

    def _apply_limits(self, dt: float) -> None:
        accel = self.max_accel
        decel = self.max_decel_estop if (self.brake_cmd or self.state == ST_STOPPING) else self.max_decel

        if self.target_speed > self.out_speed:
            self.out_speed = min(self.target_speed, self.out_speed + accel * dt)
        else:
            self.out_speed = max(self.target_speed, self.out_speed - decel * dt)

        max_d = self.max_steer_rate * dt
        if self.target_steer > self.out_steer:
            self.out_steer = min(self.target_steer, self.out_steer + max_d)
        else:
            self.out_steer = max(self.target_steer, self.out_steer - max_d)

        self.out_steer = max(-self.max_steer_deg * D2R,
                             min(self.max_steer_deg * D2R, self.out_steer))


    def _ramp_to_zero(self, dt: float, decel: float) -> None:
        self.target_speed = 0.0
        self.target_steer = 0.0
        if self.out_speed > 0:
            self.out_speed = max(0.0, self.out_speed - decel * dt)
        else:
            self.out_speed = min(0.0, self.out_speed + decel * dt)
        self.out_steer = 0.0
        self.brake_cmd = 0

    def _publish(self, dt: float) -> None:
        msg = VehicleCmd()
        msg.header.stamp = self.get_clock().now().to_msg()
        msg.speed_mps = float(self.out_speed)
        msg.steer_rad = float(self.out_steer)
        if self.state == ST_FAULT or self.brake_cmd >= 5:
            msg.brake = 0xFF   # 本车底盘只认 0xFF 为刹车（5 无效），释放靠 can_node 发 0x00
        else:
            msg.brake = 0
        msg.source = 1 if self.state == ST_REMOTE else (3 if self.state in (ST_STOPPING, ST_FAULT) else 0)
        msg.estop = bool(self.state == ST_FAULT)
        self.pub_cmd.publish(msg)

    def _status_tick(self) -> None:
        now = time.monotonic()
        msg = RdStatus()
        msg.header.stamp = self.get_clock().now().to_msg()
        msg.state = int(self.state)
        msg.fault_bits = int(self.fault_bits | self.latched_faults)
        msg.out_speed_mps = float(self.out_speed)
        msg.out_steer_rad = float(self.out_steer)
        msg.ctrl_age_ms = int(min(65535, (now - self._t_cmd) * 1000))
        msg.can_age_ms = int(min(65535, (now - self._t_can) * 1000))
        msg.estop = bool(self.state == ST_FAULT or (self.vss.estop if self.vss else False))
        msg.battery = int(self.vss.battery) if self.vss else 0
        msg.mode = 1 if self.state == ST_REMOTE else 0
        msg.rx_ok = min(65535, self.rx_ok)
        msg.rx_drop_auth = min(65535, self.rx_drop_auth)
        msg.rx_drop_seq = min(65535, self.rx_drop_seq)
        msg.rx_drop_src = min(65535, self.rx_drop_src)
        self.pub_status.publish(msg)

    def _transition(self, new_state: int, reason: str) -> None:
        if new_state == self.state:
            return
        self.get_logger().warning("状态 %s -> %s : %s"
                                  % (STATE_NAMES.get(self.state, "?"),
                                     STATE_NAMES.get(new_state, "?"), reason))
        self.state = new_state


def main(argv=None) -> None:
    rclpy.init(args=argv)
    node = SafetyNode()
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
