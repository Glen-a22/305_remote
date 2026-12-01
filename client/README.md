# 远程驾驶 · 操作端客户端（Windows）

车端（Jetson Orin，`/home/nvidia/gk/remote`）是**服务端**；本工程是**客户端**：
连车端 8443 收视频、向 7000 发控制、在本机 7001 收遥测/RTT，并用浏览器做 HUD 与手柄接入。

> 车端 / 客户端的完整启动步骤（底盘 CAN、相机、车端栈、网页）：[`docs/启动流程.md`](docs/启动流程.md)

协议、状态机、故障位全部按 `车端/车端设计文档（给windows看）.md` 实现，文档第 12 节的三组
测试向量在本工程里是**逐字节断言**（`python -m rdhost --selftest`）。

![操作端界面（真实车端 1920×1080@30）](docs/ui_real.png)

### 已在真实车端验证（2026-11-13）

| 项 | 实测 |
| --- | --- |
| 控制 | 车端 `ok` 持续增长、`seq_drop=0`、`auth_fail=0` |
| 遥测 | 20Hz，`can_age` 5–20ms |
| RTT | 6–22ms |
| 视频 | 1920×1080@30 H.264，浏览器 WebCodecs 实解码，帧间断点 0 |
| 零速 ARM | `IDLE→ARMED→REMOTE`，实际车速保持 0；`DISARM→IDLE`，无故障 |
| CAN 下发 | `0x001 = 01 01 00 00 00 00 00 00`（零速零角） |

现场细节、车端补丁与遗留问题见 [`docs/联调状态.md`](docs/联调状态.md)。

---

## 1. 一分钟了解

```
       本机（Windows）                                   车端（Jetson Orin）
 ┌──────────────────────────────┐                 ┌──────────────────────────────┐
 │  Edge/Chrome 页面（HUD）      │                 │  rd_ctrl_gw  :7000  (UDP)    │
 │   ▲ WS 127.0.0.1:7100 ────────┤                 │  rd_telemetry:7001  (UDP)    │
 │  rdhost（本工程，Python）      │                 │  rd_video    :8443  (WS)     │
 │   ├─ UDP 7000 控制 50Hz ──────┼────────────────►│                              │
 │   ├─ UDP 7001 遥测 20Hz ◄─────┼─────────────────┤  rd_safety → rd_can → can0   │
 │   ├─ WS   8443 视频   ◄───────┼─────────────────┤  (GMSL→NVENC→H.264)          │
 │   └─ G29（pygame/SDL2，后台线程）                │                              │
 └──────────────────────────────┘                 └──────────────────────────────┘
```

* 浏览器只连本机回环地址，**会话密钥不出本进程**（文档 5.7 方案 A）；
* 视频不解码，原样转发给浏览器 WebCodecs 硬解（真车 H.264；本机假车端用 MJPEG 联调）；
* 控制发送在独立的高频循环里，不受 UI 卡顿影响；挡位/断链/急停都在**下一帧**生效。

## 2. 目录

```
server/
├── rdhost/                 Python 包（无外部框架，aiohttp + pygame）
│   ├── protocol.py         UDP 线协议 + HMAC + 第 12 节测试向量
│   ├── vehicle_link.py     UDP 收发、RTT/丢包统计、Windows UDP 自愈
│   ├── control.py          客户端状态机 + 安全门控 + 50Hz 组帧
│   ├── input.py            手柄/键盘/挡位合成与降级
│   ├── gamepad.py          G29 读取（pygame/SDL2 线程）
│   ├── calibration.py      标定向导（10 步）
│   ├── video.py            车端 WS 视频代理（hello + 帧 + IDR 请求）
│   ├── hub.py              本地 HTTP/WS 网关（127.0.0.1:7100）
│   ├── app.py              装配、周期任务、CLI
│   └── __main__.py         python -m rdhost
├── web/                    HUD 页面（WebCodecs、H.264/MJPEG、标定向导、快捷键）
├── config/
│   ├── host.yaml           ★ ZeroTier 旧网络（172.22.90.99）
│   ├── zt.yaml             ★ ZeroTier 新网络（10.239.243.8）
│   ├── lan.yaml            ★ 同网段直连（192.168.0.53）
│   └── mock.yaml           本机台架配置（127.0.0.1）
├── tools/
│   ├── preflight.py        ★ 联通预检（只发零速心跳，安全）
│   ├── mock_vehicle.py     本地假车端（UDP 状态机 + MJPEG / H.264 夹具回放）
│   ├── zerotier_check.py   ZeroTier 体检（online/根节点/网络状态）
│   ├── zerotier_join.bat   加入 ZeroTier 网络（管理员）
│   └── firewall_allow_udp7001.bat
├── tests/                  55 个自动化测试（协议/控制环/标定/网关/夹具/端到端）
├── tests/fixtures/         真实 H.264/AVCC 码流夹具（验证 WebCodecs 解码）
├── start.bat               连接真实车端启动（ZeroTier 旧网络）
├── start_zt.bat            ★ ZeroTier 新网络启动
├── start_lan.bat           ★ 同网段直连启动
├── start_mock.bat          无真车、本机全链路联调
├── preflight.bat           联通测试（ZeroTier 旧网络）
├── preflight_zt.bat        ★ 联通测试（ZeroTier 新网络）
└── preflight_lan.bat       联通测试（同网段）
```

## 3. 快速开始（本机无真车也能全链路跑）

```bat
start_mock.bat
```
会自动起「假车端（含 MJPEG 视频）」+ 操作端，并打开 `http://127.0.0.1:7100/`。
按住空格 → 点「接管」→ 按 W 加速，可完整验证状态机、视频、UI 与急停。

---

## 4. 真车联通测试步骤（按顺序做）

> 前提：车端已经在跑（见 4.1），本机与车端网络互通（ZeroTier 或车内网）。

### 4.1 车端准备（在 Jetson 上，保持前台运行）

> 本工程自带车端启动脚本 `tools/start_vehicle.sh`（可 scp 到 Jetson）：
> `bash tools/start_vehicle.sh`（真实底盘）或 `bash tools/start_vehicle.sh sim`（台架，不碰 CAN）。

```bash
cd /home/nvidia/gk/remote
source /opt/ros/humble/setup.bash
source install/setup.bash
sudo bash tools/can_bringup.sh can0          # 期望 OK: can0 up
ros2 launch rd_remote rd.launch.py           # 五个节点依次起
```

另开一个终端确认接口都在：

```bash
ss -lunp | grep -E ':7000|:7001'             # 两个 UDP
ros2 node list                               # 5 个 rd_* 节点
candump can0,010:7FF                         # 能看到 02 02 ... 的底盘状态帧
```

记下车端 IP：`ip -4 addr`（本工程默认 ZeroTier `172.22.90.99`）。

### 4.2 选择接入方式（先确定走哪条路）

| 方式 | 适用 | 本机实测 | 用哪套命令 |
| --- | --- | --- | --- |
| **同网段直连** | 操作端与车端在同一 Wi-Fi/交换机 | 车端 `192.168.0.53`，RTT 6–22ms | `preflight_lan.bat` → `start_lan.bat` |
| ZeroTier（新网络） | 远程/异地，经 ZeroTier 组网 | 车端 `10.239.243.8`、本机 `10.239.243.250`（网 `743993800f86e471`），RTT 12–33ms | `preflight_zt.bat` → `start_zt.bat` |
| ZeroTier（旧网络） | 车端原有网络 | 车端 `172.22.90.99`、本机 `172.22.117.237`（网 `1d71939404a30f42`） | `preflight.bat` → `start.bat` |

ZeroTier 是否可用：

```bat
python tools\zerotier_check.py
```

要求 `online=True` 且根节点可达（>0）。本机在实验室网段曾 0/4 可达、停在
`REQUESTING_CONFIGURATION`；切到能访问 ZeroTier 的网络后两个网络都变为 `OK`。
PRIVATE 网络（如 `743993800f86e471`）需要在 `my.zerotier.com` 授权成员。

| 车端 IP 变了怎么办：本机 `ping tegra-ubuntu.local` 拿到新 IP，改 `config/lan.yaml` 的
`host` 与 `video_url`，或启动时加 `--host <IP> --video ws://<IP>:8443`。

> 本次现场勘察结果（本机 ↔ 车端网络已通、车端栈未启动、ZeroTier 出口被封）记录在
> `docs/联调状态.md`，里面有下一步的逐条命令。

### 4.3 本机网络与防火墙

1. **ZeroTier 在线**（或本机与车端同一内网）。本机当前实测 `ping 172.22.90.99` 不通，
   说明 ZeroTier 未连接/未加入网络，先解决这一层，否则后面全部会卡在“等待遥测”。
2. 放行入站 UDP 7001（**管理员**运行）：

```bat
tools\firewall_allow_udp7001.bat
```

> 为什么必须放行：车端把遥测发到「客户端 IP:7001」，这是入站 UDP。控制能发出去不代表遥测能回来。

### 4.4 改配置（车端 IP / 会话密钥）

编辑 `config/host.yaml`：

```yaml
vehicle:
  host: 172.22.90.99            # 改成你的车端 IP
  video_url: ws://172.22.90.99:8443
  session_id: 1
  session_key: rd-dev-key-change-me   # 上线前必须与车端同时更换
```

车端对应参数在 `src/rd_remote/config/rd_params.yaml`：
`rd_ctrl_gw_node.session_key` 与 `rd_telemetry_node.session_key`（两处必须一致，改完重启车端）。
密钥可以是 64 位十六进制串，也可以是普通字符串（按 UTF-8 取字节，与车端 `parse_key` 一致）。

### 4.5 联通预检（推荐先跑，只发零速心跳，车不会动）

> 预检会绑定本机 7001，**先关掉操作端**（或先别启动 `start.bat`），否则会提示端口被占用。

```bat
preflight.bat
```

期望输出（数值随现场变化）：

```
[PASS] 绑定本机 UDP 7001          收遥测/探针应答
[PASS] 收到车端遥测               120 帧（20.0Hz） 最近 32ms 前 对端 172.22.90.99:7000
[INFO] 车端状态                   state=IDLE battery=87% can_age=21ms fault=0x0000 speed=+0.00m/s
[PASS] 底盘回读                   21ms
[PASS] HMAC/会话校验              无失败
[PASS] 探针 RTT                   12.3 ms（30 个应答）
[PASS] 视频握手 hello             1920x1080@30 codec=avc1.424028 avcc=有
[PASS] 视频帧                     60 帧（30.0fps） seq 断点=0
```

任一项 FAIL，按输出末尾的“下一步”提示处理（车端未起 / 端口 / 防火墙 / ZeroTier / 密钥）。

### 4.6 启动操作端

```bat
start.bat
```

浏览器打开 `http://127.0.0.1:7100/`，检查顶栏：

| 徽标 | 期望 | 不正常时看 |
| --- | --- | --- |
| 遥测 | `<100 ms` 绿色 | 4.4 的 UDP 项、防火墙、密钥 |
| RTT | `<60 ms` 优；`>200 ms` 黄/橙 | ZeroTier 是否 DIRECT（RELAY 会高） |
| 上行丢包 | 接近 `0.0%` | 网络质量；不要“多发几遍” |
| 视频 | `~30 ms`，画面出图 | 车端 `rd_video`、8443、首帧等 IDR |
| 底盘 | `<300 ms` | 车端 can0 / 底盘上电 |

右侧「车辆」卡应显示 `IDLE`、电量、`can_age`、故障“无”。此时**车不会动**：本端只发 20Hz 零速心跳。

### 4.7 G29（免标定，内置映射）

默认映射（实测）：**A0 方向盘、A2 油门、A3 刹车、A1 离合（忽略）**。启动即用，不需要标定向导。

| 输入 | 说明 |
| --- | --- |
| 方向盘 | 左正右负；±450° 盘角对应 ±30° 前轮 |
| 油门 / 刹车 | 0–100%，踏板静止时自动归零 |
| 挡位 | **空挡 / 前进 / 后退**（排挡杆学习后由挡杆直接控制；也可用底部按钮或键盘 1/2/3） |

> 空挡踩油门无效（车不会动）；接管前必须挂前进或后退。
> 排挡杆：点「排挡杆学习」，依次挂 **前进 → 倒挡 → 空挡**（空挡一步确认无按键），保存到 `config/shifter.json`；学习后挡杆位置直接决定挡位。
> 键盘应急：W/S 油门/刹车，A/D 转向。如需自定义映射，可放 `config/g29.json`（优先于内置）。

### 4.8 接管（车必须静止、IDLE）

1. 挂 **前进**（或后退）挡——空挡踩油门无效，车不会动；
2. 点「接管」→ 车端 `ARMED` → 保持 500ms → `REMOTE`；
3. UI 状态以**遥测 `state` 为准**，按钮不会“点了就显示已接管”；
4. 接管后回 **空挡** → 只把速度置零，**车端保持 REMOTE**；想结束必须点「退出接管」→ `STOPPING` → `IDLE`。

接管被拒时，底部会显示原因（`can_age>300ms`、有故障位、车辆未静止、空挡、视频未就绪…）。

### 4.9 首次上车（安全红线）

1. **车轮架空**，确认方向盘符号（左正右负）、油门方向、速度符号与实车一致；
2. 限速先用 `control.max_speed_mps: 0.5`，确认后再提；
3. 外场把 `control.require_video_for_arm` 设为 `true`（与车端 `require_video` 一致）；
4. 先把车端 `max_speed_remote` 设小，再逐步放开；
5. 任何异常：回空挡（零速停车）或按 **急停**（锁存 FAULT）。

### 4.10 退出

点「退出接管」（发 `DISARM_REQ` 1 秒）→ 等 `IDLE`、车速 0 → 关闭窗口/`Ctrl-C`。
不要带速直接关进程。

---

## 5. 急停与复位

* 界面右下角红色「急停」或快捷键 **E**：立即连发 `ESTOP_REQ` 500ms，车端锁存 `FAULT`；
* 本地同时锁存，必须人工解除；
* 解除顺序：确认车停稳 → 在**车端**复位：

```bash
ros2 service call /rd/reset std_srvs/srv/Trigger "{}"
```

→ UI 显示车端回到 `IDLE` → 点「解除锁存」→ 才能再次接管。

## 6. 快捷键

| 键 | 作用 |
| --- | --- |
| 1 / 2 / 3 | 空挡 / 前进 / 后退（空挡踩油门无效） |
| W / S / A / D | 油门 / 刹车 / 左 / 右（键盘回退） |
| R | 倒挡开关 |
| E | 软急停 |
| I | 请求关键帧 |
| F11 | 全屏 |
| F1 | 帮助 |

页面失焦 2 秒会自动释放键盘量；挡位保持不变。

## 7. 协议实现要点（对照车端文档）

| 项 | 实现 |
| --- | --- |
| 头部 | `RD 01 type session(u32) seq(u32) hmac8`，小端 |
| HMAC | `HMAC-SHA256(key, head[0:12] ‖ payload)[0:8]`，逐字节比对文档向量 |
| 控制 | 52B，双帧冗余（新帧 + 上一帧），车端取 `frame_seq` 最大者 |
| 遥测 | 40B，本机绑定 7001 接收 |
| 探针 | 28B / 应答 32B，10Hz，EWMA RTT |
| seq | 启动时随机 `1e6..9e6`（**必须**，否则车端按回退序号丢弃） |
| 限流 | 50Hz + 10Hz ≈ 60pps，远低于车端 150pps |
| 视频 | 16B 头 `0x56 01 flags seq pts_ns` + AVCC；首帧非 IDR 自动丢弃等关键帧 |

## 8. 配置速查（`config/host.yaml`）

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `vehicle.host` | 172.22.90.99 | 车端 IP |
| `vehicle.session_key` | 默认口令 | 与车端两处一致，上线前更换 |
| `control.max_speed_mps` | 1.0 | 首次上路 0.5 |
| `control.max_steer_deg` | 30.0 | 车端 `max_steer_deg` |
| `control.arm_timeout_ms` | 2000 | 超时放弃并给出原因 |
| `control.require_video_for_arm` | false | 外场与车端 `require_video` 同步设 true |
| `control.deadman_required` | true | 挡位使能：空挡=不使能（字段名保留兼容车端 DEADMAN 位） |
| `input.source` | auto | auto / gamepad / keyboard |
| `ui.port` | 7100 | 只监听 127.0.0.1 |

## 9. 自动化测试

```bat
python -m pytest -q
```

覆盖：文档测试向量、HMAC/篡改/会话号、接管门控与全部降级路径、标定推导与持久化、
hello 转发、以及「假车端 ←→ 操作端」端到端（接管→REMOTE→油门→回空挡零速保持 REMOTE→退出接管→急停锁存）。

## 10. 排障（与车端《调试方案》L3/L4/L5 对应）

| 现象 | 最可能原因 | 处理 |
| --- | --- | --- |
| 一直“等待遥测” | 未绑 7001 / 防火墙 / 车端没起 / 密钥错 | 跑 `preflight.bat` 逐项看 |
| 有遥测、接管无效 | 密钥或会话号不一致 | 看 `link.auth_fail`；对比测试向量 |
| 接管不了（遥测 IDLE） | 空挡 / 车未停稳 / `can_age>300` | 看底部“接管受阻”原因 |
| 接管后立刻 STOPPING | 发包中断 / 车端丢包 / 显式退出 | 看发送频率与 `loss_permille` |
| 视频黑屏 | 首帧非 IDR / 8443 不可达 | 点「请求关键帧」；跑 preflight 视频项 |
| 有帧但一直黑屏，服务端 `avccLen=0` | 车端 hello 未带 SPS/PPS（首个 IDR 前就发 hello） | 客户端已自愈：从 IDR 提取 SPS/PPS；未恢复则点「请求关键帧」 |
| HUD 丢包 99.9% 但 RTT 正常 | 车端 `loss_permille` 首包统计缺陷（`expected=seq+1`） | 客户端显示“统计异常”并以探针为准；车端一行补丁见 `docs/联调状态.md` |
| 画面卡住但 WS 未断 | TCP 队头阻塞 | 看「视频最近帧」毫秒数，>400ms 告警 |
| FAULT 无法恢复 | 锁存故障 | 车端 `/rd/reset` 后再「解除锁存」 |
| 车端重启后本端永久收不到遥测 | Windows UDP 收到 ICMP 错误后套接字失效 | 已内置 `SIO_UDP_CONNRESET` + 30s 自愈；仍异常则重启 `start.bat` |

## 11. 已知限制

* **接管期间始终发送 DEADMAN**：空挡只把速度置零，车端保持 REMOTE；只有“退出接管”/急停/断链才退出。车端协议本身未改。

* **发送间隔**：Windows 事件循环定时器粒度 15.6ms，实测行驶中 49.8Hz、间隔 p99 ≈ 32ms
  （空闲 20Hz、p99 ≈ 63ms）。远低于车端 200ms 减速 / 500ms 停车阈值，安全裕度足够；
  若需 <5ms 抖动，可把控制环改成独立高精度线程（`control.py` 已与 IO 解耦，改动面小）。
* 假车端默认 MJPEG，也可回放真实 H.264/AVCC 夹具（`tests/fixtures/`）；真车是 H.264，走 WebCodecs。
* 车端已知问题：`hello.avcc` 偶发为空（客户端已从 IDR 自建 SPS/PPS 自愈）、
  `loss_permille` 首包统计缺陷（客户端显示“统计异常”并以探针为准）。详见 `docs/联调状态.md`。
* G29 力反馈（FFB）未接；不影响驾驶。
* 不实现 AUTO 模式抢占（车端当前也未启用）。

## 12. 安全提示

1. 首次上真车**必须架空车轮**；
2. 上线前更换 `session_key`，并在车端/本机同时改；
3. 外场设 `require_video_for_arm: true`；
4. 急停是软件急停，最终安全依赖底盘与车端安全层（见上位文档 R1：CAN 静默自停必须与厂商确认）；
5. 不要在行驶中关闭操作端；先 DISARM、停稳、再退。
