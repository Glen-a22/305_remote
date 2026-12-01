# 305_remote — 远程驾驶（操作端 + 车端）

## 目录

- `client/`：Windows 操作端（Python + aiohttp + pygame + WebCodecs）
- `vehicle/`：Jetson 车端 ROS 2 包（`rd_remote` / `rd_msgs`）与工具

## 快速开始（操作端）

```powershell
cd client
python -m pip install -r requirements.txt
copy config\wan.yaml config\wan.local.yaml
# 编辑 wan.local.yaml，填入车端隧道 IP 和 session_key
python -m rdhost --config config\wan.local.yaml --open
```

> `config/*.yaml` 里的 `session_key` 已替换为 `CHANGE_ME`，运行前必须与车端一致。
> 正式使用请改为强密钥，不要提交真实密钥。

## 车端（Jetson）

```bash
cd vehicle
source /opt/ros/humble/setup.bash
colcon build --symlink-install
source install/setup.bash
sudo bash tools/can_bringup.sh can0
ros2 launch rd_remote rd.launch.py
ros2 service call /rd/reset std_srvs/srv/Trigger "{}"
```

## 网络

- 远程：操作端与车端分别通过 WireGuard 连到公网 VPS，使用 `10.66.0.0/24`
- 本机联调：`config/mock.yaml` + `tools/mock_vehicle.py`
- 旧 ZeroTier 配置仍保留在 `client/config/zt.yaml`

## 安全

- 不要提交 `*.key`、WireGuard 私钥、`session_key`、日志
- `config/g29.json`、`config/shifter.json` 是机器标定文件，已被忽略
- 上线前轮换会话密钥，并限制 VPS 安全组只开放 51820/UDP 与必要 SSH

## 测试

```powershell
cd client
python -m pytest -q
```