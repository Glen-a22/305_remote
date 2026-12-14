# 远程驾驶 · 启动流程（车端 + 客户端）

> **v2.1 · 2026-12-14**
>
> 当前主链路：**WireGuard（VPS 47.93.118.173）**，车端 `10.66.0.2`、客户端 `10.66.0.3`。
> 视频：**四路 GMSL**（前/后/左/右），车端 8443–8446，客户端四画面。
> 备用链路：同网段 `192.168.0.x` 直连；ZeroTier 仅作救援，不用于驾驶。
>
> 适用仓库：
>
> - 车端：`/home/nvidia/gk/remote`
> - 客户端：`E:\305_remote\server`

---

## 0. 拓扑与端口

| 节点           | WireGuard（主）       | 同网段（备）    | ZeroTier（救援） |
| -------------- | --------------------- | --------------- | ---------------- |
| 车端 Jetson    | `10.66.0.2`           | `192.168.0.53`  | `10.239.243.8`   |
| 客户端 Windows | `10.66.0.3`           | `192.168.0.144` | `10.239.243.250` |
| VPS            | `47.93.118.173:51820` | —               | —                |

| 端口   | 协议   | 用途                                    |
| ------ | ------ | --------------------------------------- |
| `7000` | UDP    | 控制指令（客户端 → 车端）               |
| `7001` | UDP    | 遥测/RTT（客户端本机绑定）              |
| `8443` | TCP/WS | 前视视频                                |
| `8444` | TCP/WS | 后视视频                                |
| `8445` | TCP/WS | 左视视频                                |
| `8446` | TCP/WS | 右视视频                                |
| `7100` | HTTP   | 客户端本地网页 `http://127.0.0.1:7100/` |

相机映射（按你当前接的接口）：

| 接口           | 前       | 后       | 左       | 右       |
| -------------- | -------- | -------- | -------- | -------- |
| `video0_1_2_3` | `video1` | `video2` | `video3` | `video0` |
| `video4_5_6_7` | `video6` | `video5` | `video7` | `video4` |

> `start_video4.sh` 默认按 **`video0_1_2_3`** 写死：前 1、后 2、左 3、右 0。
> 如果插的是 `video4_5_6_7`，把脚本里四行 `start_one` 改成前 6 / 后 5 / 左 7 / 右 4。

---

## 1. 一页速览

```
【车端】每次上电都要做
1) cd /home/nvidia/gk/remote
2) sudo bash tools/can_bringup.sh can0
3) bash start_video4.sh normal          # 弱网用 weak
4) source /opt/ros/humble/setup.bash
   source install/setup.bash
   ros2 launch rd_remote rd.launch.py video:=false
5) ros2 service call /rd/reset std_srvs/srv/Trigger "{}"

【客户端】
6) 确认 WireGuard 隧道 pc 已启用：ping 10.66.0.2
7) preflight_wan.bat
8) start_wan.bat                        # 自动打开 http://127.0.0.1:7100/
9) 挂「前进」或「后退」→ 点「接管」
```

车端顺序不能反：**先 CAN，再视频，再控制栈，最后复位**。

---

## 2. 车端启动（Jetson）

### 2.1 上电与网络

1. 车端上电，确认 5G/Wi-Fi 已连。
2. 查看地址：

```bash
ip -4 addr | grep -E '10\.66\.|192\.168\.'
# 期望：wg0 10.66.0.2/24；Wi-Fi 192.168.0.53/24
```

3. 确认 WireGuard 隧道：

```bash
sudo wg show
# 期望：interface: wg0，peer 有 latest handshake
```

> 行驶中不要切换网络（5G ↔ Wi-Fi ↔ ZeroTier），会直接断控制/视频。

### 2.2 启用底盘 CAN（每次开机都要做）

```bash
cd /home/nvidia/gk/remote
sudo bash tools/can_bringup.sh can0
# 期望最后一行：OK: can0 up

ip -details link show can0 | head -3
# 期望：state UP ... can state ERROR-ACTIVE
```

确认底盘在发状态帧：

```bash
candump can0,010:7FF
# 期望：can0  010  [8]  02 02 00 00 00 00 3E 00
#       can0  010  [8]  02 02 00 00 00 00 3E 08   （急停）
```

> 没有 `02 02` 开头的帧：先查底盘是否上电、CAN 线/终端电阻、波特率是否 500k。

### 2.3 启动四路视频

```bash
cd /home/nvidia/gk/remote

# 正常档：前 2.2M / 后 1.2M / 左右 0.8M，总约 5.0 Mbps
bash start_video4.sh normal

# 弱网档：前 1.2M / 后 0.6M / 左右 0.25M，总约 2.3 Mbps
# bash start_video4.sh weak
```

> 切 normal/weak 前先退出接管、停车；脚本会先 `pkill` 旧的四路，等 1 秒再起。
> 不要在行驶中切档。

也可以直接跑封装脚本：

```bash
bash start_video4_normal.sh
# 或
bash start_video4_weak.sh
```

确认四路都在听：

```bash
ss -ltnp | grep -E ':844[3-6]'
# 期望四行：8443/8444/8445/8446

ls -l /tmp/rdvideo_*.log
tail -n 20 /tmp/rdvideo_front.log
```

四路节点名：`rd_video_front`、`rd_video_rear`、`rd_video_left`、`rd_video_right`。

> 首次部署或改过 `src` 后，先 `colcon build --symlink-install`，否则 `ros2 run` 找不到新参数/新代码。
> `start_video4.sh` 内部会 source `install/setup.bash`。

> **不要**在四路模式下再让 `ros2 launch` 启动自带的单路 `rd_video`（默认 `video:=true`），
> 否则它会抢 8443，前视起不来。四路必须配 `video:=false`（见 2.4）。

**相机自检（可选）**：

```bash
v4l2-ctl -d /dev/video1 --info | grep 'Card type'
v4l2-ctl -d /dev/video1 --list-formats        # 需要 UYVY
timeout 10 gst-launch-1.0 v4l2src device=/dev/video1 io-mode=2 num-buffers=10 \
  ! video/x-raw,format=UYVY,width=1920,height=1080,framerate=30/1 ! fakesink
# 正常约 0.5s 结束；超过 5s 说明该相机链路没出流
```

> 这颗 IMX390 的 V4L2 **只支持 30fps**；设 20/15/12fps 会 `not-negotiated`。
> 省流量靠 `normal/weak` 降分辨率+码率，不要改 fps。

### 2.4 启动控制栈

```bash
cd /home/nvidia/gk/remote
source /opt/ros/humble/setup.bash
source install/setup.bash
ros2 launch rd_remote rd.launch.py video:=false
```

`video:=false` 只起 4 个控制节点：

- `rd_can_node`
- `rd_safety_node`
- `rd_ctrl_gw_node`
- `rd_telemetry_node`

加上 2.3 的 4 个 `rd_video_*`，一共 **8 个 rd_* 节点**。

台架/无底盘时：

```bash
ros2 launch rd_remote rd.launch.py backend:=sim video:=false
```

> **注意**：`python tools\ssh_exec.py --start-real` 启动的是默认 `rd.launch.py`（`video:=true`），
> 只适合单路调试。四路请用本页两条命令；不要用 `--start-real` 配 `start_video4.sh`。

**单路调试模式**（只用一颗相机时）：

```bash
bash stop_video4.sh                    # 先停四路，释放 8443
ros2 launch rd_remote rd.launch.py     # 默认 video:=true，用 rd_params.yaml 的 device
```

`rd_params.yaml` 当前 `device: /dev/video1`（前视）。

### 2.5 启动后必须复位一次

车端启动瞬间，`rd_safety` 可能在首帧底盘状态到达前锁存 `CAN_TIMEOUT(0x0001)`，必须复位：

```bash
source /opt/ros/humble/setup.bash
source /home/nvidia/gk/remote/install/setup.bash
ros2 service call /rd/reset std_srvs/srv/Trigger "{}"
# 期望：success=True message='faults cleared, state=IDLE'
```

如果复位后仍是 FAULT：看 `candump can0,010:7FF` 是否有帧、`can_age` 是否 <300ms。

### 2.6 启动验证

```bash
ss -lunp | grep -E ':7000|:7001'          # 控制 + 遥测
ss -ltnp | grep -E ':844[3-6]'            # 四路视频
ros2 node list | grep rd_                 # 期望 8 个
candump can0,010:7FF                      # 底盘状态帧
```

### 2.7 停止车端

```bash
cd /home/nvidia/gk/remote
bash tools/rd_stop.sh          # 停控制栈 + 四路视频
# 或只停视频：
bash stop_video4.sh
```

`rd_stop.sh` 会同时停 `rd_can`、`rd_safety`、`rd_ctrl_gw`、`rd_telemetry` 和所有 `rd_video`。

---

## 3. 客户端启动（Windows）

### 3.1 首次/换机准备

```bat
cd /d E:\305_remote\server
python -m pip install -r requirements.txt
tools\firewall_allow_udp7001.bat        （管理员，仅一次）
```

确认 **WireGuard 隧道 `pc` 已启用**：

- 托盘 WireGuard → `pc` → Activate；

- 或管理员执行：

  ```bat
  "C:\Program Files\WireGuard\wireguard.exe" /installtunnelservice E:\305_remote\wg\pc.conf
  ```

- 验证：

  ```bat
  ping 10.66.0.2
  ```

### 3.2 检查配置

`config\wan.yaml`：

```yaml
vehicle:
  host: 10.66.0.2
  control_port: 7000
  telemetry_port: 7001
  video_url: ws://10.66.0.2:8443
  video_urls:
    front: ws://10.66.0.2:8443
    rear:  ws://10.66.0.2:8444
    left:  ws://10.66.0.2:8445
    right: ws://10.66.0.2:8446
  session_id: 1
  session_key: rd-dev-key-change-me
```

- `session_key` 必须与车端 `rd_params.yaml` 的 **两处**（`rd_ctrl_gw_node`、`rd_telemetry_node`）一致；
- 上线前必须换掉默认密钥；
- 四路视频必须写 `video_urls`；只写 `video_url` 时页面只有前视。

### 3.3 联通预检（先关掉已运行的客户端）

```bat
preflight_wan.bat
```

它等价于：

```bat
python tools\preflight.py --config config\wan.yaml
```

期望除「会话密钥仍是默认值」的 WARN 外全部 PASS：遥测 20Hz、HMAC 无失败、RTT、视频 hello、视频 30fps。

> 预检只验证 **前视 8443**；后/左/右三路启动后在网页四画面里确认。
> 如果 `ping 10.66.0.2` 因 ICMP 被拦但端口通，可直接跑上面的 `python tools\preflight.py ...`。

### 3.4 启动服务

```bat
start_wan.bat
```

等价于：

```bat
cd /d E:\305_remote\server
python -m rdhost --config config\wan.yaml --open
```

- `--open` 自动打开 `http://127.0.0.1:7100/`；
- 日志：`logs\rd_host.log`、`logs\flight-*.jsonl`；
- 本机序号：`logs\seq.json`。

### 3.5 网页上确认

| 项       | 期望                                 |
| -------- | ------------------------------------ |
| 四画面   | 前视主画面 + 后视 + 左/右视都有图    |
| 遥测     | `<100 ms` 绿色                       |
| RTT      | `<60 ms` 优；`>200 ms` 黄/橙         |
| 控制丢包 | 接近 `0.0%`（5 秒窗口）              |
| 视频     | 约 `30 ms`，画面连续                 |
| 车辆状态 | `IDLE`、`fault=0`、`can_age <300 ms` |

- 倒车挡会自动把**后视换到主画面**、前视缩到上方；
- 右上角 ☰ 抽屉里有累计丢包、RTT p95、视频丢帧/秒；
- 鼠标静止 3 秒顶/底栏自动隐藏。

### 3.6 G29 / 排挡杆 / 挡位

默认映射（免标定）：

| 输入      | 说明                               |
| --------- | ---------------------------------- |
| 方向盘 A0 | 左正右负；±450° 盘角对应 ±30° 前轮 |
| 油门 A2   | 0–100%，静止自动归零               |
| 刹车 A3   | 0–100%                             |
| 离合 A1   | 忽略                               |

- 踏板/方向盘方向不对：点页面「标定」，按 10 步向导踩一遍，保存到 `config\g29.json`；
- 排挡杆：点「排挡杆学习」，依次挂 **前进 → 倒挡 → 空挡**，保存到 `config\shifter.json`；
  学习后挡杆位置直接决定挡位；
- 也可以用页面按钮或键盘 `1/2/3`（空挡/前进/后退）。

> 空挡踩油门无效，车不会动；接管前必须挂前进或后退。

### 3.7 接管与行驶

1. 车必须 **IDLE、静止、无故障**，`can_age <300ms`；
2. 挂 **前进** 或 **后退**；
3. 点「接管」→ 车端 `ARMED` → 保持 500ms → `REMOTE`；
4. 接管后回 **空挡**：只把目标速度置 0，**车端保持 REMOTE**，不会自动退出；
5. 想结束：点「退出接管」→ `STOPPING` → `IDLE`。

接管被拒时看页面底部原因：空挡、车未停稳、`can_age>300ms`、有故障位、视频未就绪等。

**急停**：页面右下角红色「急停」或快捷键 `E` → 车端锁存 `FAULT`；确认车停稳后：

1. 车端执行 `/rd/reset`（见 2.5）；
2. 页面点「解除锁存」；
3. 重新挂挡 → 接管。

### 3.8 停止

1. 点「退出接管」，等 `IDLE`、车速 0；
2. 关闭网页/`Ctrl-C` 客户端；
3. 再停车端：

```bash
bash /home/nvidia/gk/remote/tools/rd_stop.sh
```

**不要带速直接关客户端，也不要先杀车端。**

---

## 4. 备用网络

### 4.1 同网段直连（实验室最快）

| 项   | 值                                         |
| ---- | ------------------------------------------ |
| 车端 | `192.168.0.53`                             |
| 本机 | `192.168.0.144`                            |
| 配置 | `config\lan.yaml`（已配四路 `video_urls`） |
| 预检 | `preflight_lan.bat`                        |
| 启动 | `start_lan.bat`                            |

优点：延迟 2–10ms、带宽大、不依赖 VPS。
注意：Wi-Fi AP 隔离、DHCP 改 IP、明文无加密；只建议在实验室用。

### 4.2 ZeroTier（救援，不用于驾驶）

| 项   | 值                                        |
| ---- | ----------------------------------------- |
| 车端 | `10.239.243.8`                            |
| 本机 | `10.239.243.250`                          |
| 配置 | `config\zt.yaml`（已配四路 `video_urls`） |
| 预检 | `preflight_zt.bat`                        |
| 启动 | `start_zt.bat`                            |

ZeroTier 根节点不通时会停在 `REQUESTING_CONFIGURATION`；走中继时 RTT 450ms+，**不适合驾驶**。
仅用于 WireGuard/VPS 故障时 SSH 上车救援。

### 4.3 WireGuard 断了怎么办

1. 看托盘 WireGuard 是否 Activate 了 `pc`；

2. `ping 10.66.0.2`；

3. 车端：

   ```bash
   sudo wg show
   sudo systemctl status wg-quick@wg0
   ```

4. 还不行就切 LAN/ZT 上车排查，修好后再切回。

> **同一时间只跑一个客户端配置**（7001 只能绑一次）；不要同时启动 `start_wan` 和 `start_lan`。

---

## 5. 每次上车检查清单

1. 车端 `can0` UP，`candump can0,010:7FF` 有 `02 02` 帧；
2. 四路视频 8443–8446 都在听，`/tmp/rdvideo_*.log` 无报错；
3. 控制栈 7000/7001 在听，`ros2 node list` 有 8 个 `rd_*`；
4. 已执行 `/rd/reset`，网页 `state=IDLE`、`fault=0`、`can_age<300ms`；
5. 客户端预检无 FAIL（默认密钥 WARN 可接受，但上线前必须换），网页四画面都有图；
6. G29 方向/油门/刹车方向正确，挡杆挡位正确；
7. **车轮架空**，挂前进挡 → 接管 → 低速验证方向/油门符号；
8. 外场把客户端 `require_video_for_arm` 与车端 `require_video` 都设为 `true`。

---

## 6. 常见问题

| 现象                                    | 处理                                                         |
| --------------------------------------- | ------------------------------------------------------------ |
| `preflight_wan.bat` 提示 10.66.0.2 不通 | WireGuard 隧道没启用；看托盘/VPS 握手                        |
| 预检收不到遥测                          | 车端栈没起 / `can0` 没起 / 本机防火墙 UDP 7001 / 密钥不一致  |
| 8443 拒绝连接                           | `rd_video_front` 没起，或相机打不开；看 `/tmp/rdvideo_front.log` |
| 只有 8443，没有 8444–8446               | `start_video4.sh` 失败；或 `ros2 launch` 用了默认 `video:=true` 抢了 8443 |
| 8443 `Address already in use`           | 单路 `rd_video` 还在跑；`stop_video4.sh` 后重新 `video:=false` 启动 |
| 网页只有一个画面                        | `config\wan.yaml` 没配 `video_urls`，或用了旧的单路配置      |
| 启动即 FAULT 0x0001                     | 正常现象，调用 `/rd/reset`                                   |
| 接管被拒                                | 空挡 / 车未停稳 / `can_age>300` / 有故障位 / 视频未就绪      |
| 四路画面卡顿                            | 切 `start_video4.sh weak`；查 5G/WireGuard 上行；`video_timeout_ms: 800` |
| 空挡踩油门没反应                        | 设计如此：空挡不使能动力                                     |
| 空挡踩刹车没反应                        | 当前 `input.py` 在空挡把 brake 清零；需要空挡刹车要改这一处  |
| 车端重启后客户端无画面                  | 客户端会自动重连；确认车端栈已重启并 `/rd/reset`             |
| LAN 下 ping 不通车端                    | 实验室 Wi-Fi 开了 AP 隔离；改用 WireGuard 或车载小路由       |

---

## 7. 文件与日志速查

### 车端

| 用途         | 路径                                                         |
| ------------ | ------------------------------------------------------------ |
| 四路视频启动 | `start_video4.sh` / `start_video4_normal.sh` / `start_video4_weak.sh` |
| 停四路视频   | `stop_video4.sh`                                             |
| 启用 CAN     | `tools/can_bringup.sh`                                       |
| 停全部       | `tools/rd_stop.sh`                                           |
| 统一参数     | `src/rd_remote/config/rd_params.yaml`                        |
| launch       | `src/rd_remote/launch/rd.launch.py`                          |
| 四路日志     | `/tmp/rdvideo_front.log`、`_rear`、`_left`、`_right`         |
| 控制栈日志   | 前台终端；用 `ssh_exec --start-real` 时在 `/tmp/rd_launch.log` |

### 客户端

| 用途                | 路径                                                         |
| ------------------- | ------------------------------------------------------------ |
| 主配置（WireGuard） | `config\wan.yaml`                                            |
| LAN / ZT 备用       | `config\lan.yaml`、`config\zt.yaml`                          |
| 启动                | `start_wan.bat` / `start_lan.bat` / `start_zt.bat`           |
| 预检                | `preflight_wan.bat` / `preflight_lan.bat` / `preflight_zt.bat` |
| 手柄标定            | `config\g29.json`                                            |
| 挡杆映射            | `config\shifter.json`                                        |
| 日志                | `logs\rd_host.log`、`logs\flight-*.jsonl`                    |
| 序号                | `logs\seq.json`                                              |

---

