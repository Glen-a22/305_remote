"""远程驾驶车端启动文件。

启动顺序（安全层先于网络层，保证"先有刹车再接油门"）：
  1. rd_can       —— 打开 CAN，先把零速指令流建立起来
  2. rd_safety    —— 状态机接管 /rd/vehicle_cmd
  3. rd_ctrl_gw   —— 打开 UDP 7000
  4. rd_telemetry —— 打开 UDP 7001
  5. rd_video     —— 相机 + 编码 + WS 8443
  6. rd_lidar     —— 雷达点云俯视化 + WS 8447

用法：
  ros2 launch rd_remote rd.launch.py
  ros2 launch rd_remote rd.launch.py video:=false          # 只调控制链路
  ros2 launch rd_remote rd.launch.py lidar:=false          # 不启雷达可视化
  ros2 launch rd_remote rd.launch.py backend:=sim          # 无底盘台架
"""

from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, TimerAction
from launch.conditions import IfCondition
from launch.substitutions import LaunchConfiguration, PathJoinSubstitution
from launch_ros.actions import Node
from launch_ros.substitutions import FindPackageShare


def generate_launch_description() -> LaunchDescription:
    params = PathJoinSubstitution([FindPackageShare("rd_remote"), "config", "rd_params.yaml"])

    backend = LaunchConfiguration("backend")
    ifname = LaunchConfiguration("ifname")
    start_video = LaunchConfiguration("video")
    start_lidar = LaunchConfiguration("lidar")

    can = Node(
        package="rd_remote", executable="rd_can", name="rd_can_node",
        output="screen",
        parameters=[params, {"backend": backend, "ifname": ifname}],
    )
    safety = Node(
        package="rd_remote", executable="rd_safety", name="rd_safety_node",
        output="screen", parameters=[params],
    )
    gw = Node(
        package="rd_remote", executable="rd_ctrl_gw", name="rd_ctrl_gw_node",
        output="screen", parameters=[params],
    )
    tel = Node(
        package="rd_remote", executable="rd_telemetry", name="rd_telemetry_node",
        output="screen", parameters=[params],
    )
    video = Node(
        package="rd_remote", executable="rd_video", name="rd_video_node",
        output="screen", parameters=[params],
        condition=IfCondition(start_video),
    )
    lidar = Node(
        package="rd_remote", executable="rd_lidar", name="rd_lidar_node",
        output="screen", parameters=[params],
        condition=IfCondition(start_lidar),
    )

    return LaunchDescription([
        DeclareLaunchArgument("backend", default_value="socketcan",
                              description="socketcan | sim"),
        DeclareLaunchArgument("video", default_value="true",
                              description="是否启动视频节点"),
        DeclareLaunchArgument("lidar", default_value="true",
                              description="是否启动雷达俯视节点"),
        DeclareLaunchArgument("ifname", default_value="can0",
                              description="CAN 接口名（台架可用 vcan0）"),
        can,
        TimerAction(period=0.6, actions=[safety]),
        TimerAction(period=1.2, actions=[gw, tel]),
        TimerAction(period=1.8, actions=[video]),
        TimerAction(period=2.4, actions=[lidar]),
    ])
