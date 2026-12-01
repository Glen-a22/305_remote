"""远程驾驶操作端客户端（Windows）。

车端（Jetson）是服务端；本工程是客户端：收视频、发控制、收遥测信令。

模块划分::

    protocol.py      UDP 线协议（52B 控制 / 40B 遥测 / 28B 探针 / HMAC）
    vehicle_link.py  UDP 收发与链路统计（绑定 7001）
    control.py       请求态状态机 + 安全门控 + 50Hz 组帧
    gamepad.py       G29 读取（pygame/SDL2）与标定模型
    calibration.py   标定向导
    input.py         输入合成与安全降级
    video.py         车端 WS 视频代理
    hub.py           本地 HTTP/WS 网关（浏览器 UI）
    app.py           装配、周期任务、CLI
"""

__version__ = "0.1.0"
