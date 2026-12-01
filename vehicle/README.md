# 远程驾驶车端（rd_remote）

Jetson Orin 上的远程驾驶车端实现：CAN 收发、安全仲裁、UDP 控制/遥测、WebSocket 视频。
上位系统设计见 `~/gk/远程驾驶设计文档.md`。

## 目录

```
remote/
├── src/
│   ├── rd_msgs/                 自定义消息（RemoteCmd / VehicleCmd / VehicleState / RdStatus / VideoStatus）
│   └── rd_remote/               ament_python 包
│       ├── rd_remote/
│       │   ├── protocol.py      UDP 线协议（控制/遥测/探针 + HMAC）
│       │   ├── can_codec.py     CAN 报文编解码（0x001 / 0x010）
│       │   ├── can_io.py        socketcan 与仿真底盘
│       │   ├── can_node.py      CAN 收发节点（唯一写总线）
│       │   ├── safety_node.py   状态机/看门狗/限幅（唯一写控制话题）
│       │   ├── ctrl_gw_node.py  UDP 7000 控制网关
│       │   ├── telemetry_node.py UDP 7001 遥测
│       │   └── video_node.py    GMSL→NVENC→WebSocket(H.264/AVCC)
│       ├── config/rd_params.yaml   唯一配置入口
│       └── launch/rd.launch.py
├── tools/                       自检/联调/取证工具
├── web/index.html               WebCodecs 视频调试页
├── systemd/                     生产部署单元
└── docs/
    ├── 车端设计文档.md          ★ Windows 客户端开发依据
    ├── 启动文档.md
    └── 调试方案.md
```

## 快速开始

```bash
cd /home/nvidia/gk/remote
source /opt/ros/humble/setup.bash
colcon build --symlink-install
source install/setup.bash

sudo bash tools/can_bringup.sh can0          # 真实底盘
# 或台架：无底盘
ros2 launch rd_remote rd.launch.py backend:=sim

python3 tools/rd_selftest.py                 # 自检
python3 tools/rd_flow_test.py --host 127.0.0.1   # 状态机验收
python3 tools/rd_video_probe.py --host 127.0.0.1 # 视频验收
```

## 五条设计约束

1. **唯一写者**：`rd_safety` 是 `/rd/vehicle_cmd` 唯一发布者；`rd_can` 是 CAN 唯一读写者。
2. **先判安全再算控制**：看门狗/急停在生成指令之前完成。
3. **失联即停车**：控制断链 500ms、视频中断 400ms、CAN 静默 300ms 都收敛到零速。
4. **绝对量指令 + 双帧冗余**：不重传，丢包只影响时效不影响正确性。
5. **进程隔离**：视频崩溃不得影响安全层（systemd 各自 Restart）。

## 已验证

| 项 | 结果 |
|---|---|
| 控制链路（sim） | 状态机 9/9 PASS |
| 控制链路（vcan0 + 独立仿真底盘） | 状态机 9/9 PASS |
| 视频链路（GMSL 1080p30 → NVENC → WS） | 30fps / 3.5Mbps / 关键帧 1s，PASS |
| 真实底盘 CAN | 仅做只读解析（0x010：02 02 / batt 62 / flags 0x08）；**未向实车下发任何运动指令** |

## 安全提示

- 首次上真车必须架空车轮；
- `require_video` 外场必须设 `true`；
- 上线前更换 `session_key`；
- 底盘是否"CAN 静默自停"必须与厂商确认（见上位文档 R1）。
