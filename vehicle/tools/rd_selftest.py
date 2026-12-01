#!/usr/bin/env python3
"""rd_selftest.py —— 车端上线前自检（对应设计文档 6.8 的 Pre-arm Checklist）。

不启动 ROS，只做静态与链路检查，可在发车前 10 秒跑完：
  python3 tools/rd_selftest.py
  python3 tools/rd_selftest.py --iface can0 --device /dev/video0
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "rd_remote"))
from rd_remote import can_codec  # noqa: E402

OK, WARN, FAIL = "OK  ", "WARN", "FAIL"
results = []


def add(name: str, status: str, detail: str = "") -> None:
    results.append((name, status, detail))


def run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception as exc:  # noqa: BLE001
        return "ERR:%s" % exc


def check_can(iface: str) -> None:
    out = run(["ip", "-details", "link", "show", iface])
    if "state UP" in out:
        add("CAN %s 已启用" % iface, OK, out.splitlines()[0].strip()[:60])
    else:
        add("CAN %s 已启用" % iface, FAIL, "执行 tools/can_bringup.sh")

    parent = iface if iface else "can0"
    try:
        s = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        s.bind((parent,))
        s.settimeout(2.0)
        got = None
        import time
        t0 = time.time()
        while time.time() - t0 < 2.5:
            raw = s.recv(16)
            from rd_remote.can_io import CAN_FRAME, CAN_EFF_MASK
            cid, dlc, data = CAN_FRAME.unpack(raw)
            data = data[:dlc]
            if can_codec.looks_like_status(data):
                got = (cid & CAN_EFF_MASK, data)
                break
        s.close()
        if got:
            st = can_codec.decode_status(got[0], got[1], True)
            add("底盘状态帧 0x010", OK, "id=0x%03X batt=%d%% flags=0x%02X estop=%s"
                % (got[0], st.battery, st.flags, st.estop))
        else:
            add("底盘状态帧 0x010", WARN, "2.5s 内未收到 02 02 帧（底盘未上电？）")
    except Exception as exc:  # noqa: BLE001
        add("底盘状态帧 0x010", FAIL, str(exc))


def check_camera(device: str) -> None:
    if not os.path.exists(device):
        add("相机 %s" % device, FAIL, "设备不存在")
        return
    out = run(["v4l2-ctl", "-d", device, "--info"])
    card = "?"
    for line in out.splitlines():
        if "Card type" in line:
            card = line.split(":", 1)[1].strip()
    if card == "?":
        add("相机 %s" % device, WARN, "无法读取 Card type")
    elif "twgmsl" in card or "USB" in card or "Camera" in card:
        add("相机 %s" % device, OK, card)
    else:
        add("相机 %s" % device, WARN, "未知型号: %s" % card)


def check_camera_fps(devices: list[str], seconds: float, min_fps: float) -> None:
    """实测每路相机的真实出帧率。

    v4l2-ctl / 相机工具显示的 "30 fps" 是协商参数，不是实际出帧率；
    多路 GMSL 链路失锁时协商仍然是 30fps，但真实只有 1fps。
    """
    bench = os.path.join(os.path.dirname(__file__), "rd_cam_bench.py")
    for dev in devices:
        try:
            out = subprocess.run(
                [sys.executable, bench, "--devices", dev, "--seconds", str(seconds),
                 "--mode", "raw"],
                capture_output=True, text=True, timeout=seconds + 25).stdout
        except Exception as exc:  # noqa: BLE001
            add("相机实测帧率 video%s" % dev, WARN, "测量失败: %s" % exc)
            continue
        fps = None
        for line in out.splitlines():
            if "fps" in line and "→" in line:
                try:
                    fps = float(line.split("→")[1].strip().split()[0])
                except (IndexError, ValueError):
                    pass
        if fps is None:
            add("相机实测帧率 video%s" % dev, WARN, "未取到帧率")
        elif fps < min_fps:
            add("相机实测帧率 video%s" % dev, FAIL,
                "%.1f fps < %.0f（链路失锁/线缆/供电，非传输问题）" % (fps, min_fps))
        else:
            add("相机实测帧率 video%s" % dev, OK, "%.1f fps" % fps)


def check_encoder() -> None:
    out = run(["gst-inspect-1.0", "nvv4l2h264enc"])
    if "Factory Details" in out or "Pad Templates" in out:
        add("H.264 硬编码 nvv4l2h264enc", OK, "Jetson NVENC 可用")
    else:
        add("H.264 硬编码 nvv4l2h264enc", WARN, "不可用，将回退 x264enc（CPU 占用高）")


def check_ports(ports: list[int]) -> None:
    for port in ports:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.bind(("0.0.0.0", port))
            add("UDP 端口 %d" % port, OK, "可绑定")
        except OSError as exc:
            add("UDP 端口 %d" % port, FAIL, str(exc))
        finally:
            s.close()


def check_ws_port(port: int) -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("0.0.0.0", port))
        add("TCP 端口 %d (视频)" % port, OK, "可绑定")
    except OSError as exc:
        add("TCP 端口 %d (视频)" % port, FAIL, str(exc))
    finally:
        s.close()


def check_disk() -> None:
    usage = shutil.disk_usage("/")
    free_gb = usage.free / (1024 ** 3)
    if free_gb < 2:
        add("磁盘余量", FAIL, "%.1f GB" % free_gb)
    elif free_gb < 10:
        add("磁盘余量", WARN, "%.1f GB（录制限额请调小）" % free_gb)
    else:
        add("磁盘余量", OK, "%.1f GB" % free_gb)


def check_key() -> None:
    import re
    path = os.path.join(os.path.dirname(__file__), "..", "src", "rd_remote", "config", "rd_params.yaml")
    try:
        text = open(path, encoding="utf-8").read()
    except OSError:
        add("会话密钥", WARN, "读不到 rd_params.yaml")
        return
    if "rd-dev-key-change-me" in text:
        add("会话密钥", WARN, "仍为默认值，上线前必须修改")
    else:
        add("会话密钥", OK, "已自定义")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iface", default="can0")
    ap.add_argument("--device", default="/dev/video0")
    ap.add_argument("--skip-can", action="store_true")
    ap.add_argument("--fps-check", action="store_true", help="实测每路相机真实帧率（较慢，每路 3s）")
    ap.add_argument("--devices", default="0,2,4,6", help="参与帧率实测的设备号")
    ap.add_argument("--fps-seconds", type=float, default=3.0)
    ap.add_argument("--min-fps", type=float, default=20.0)
    args = ap.parse_args()

    if not args.skip_can:
        check_can(args.iface)
    else:
        add("CAN 检查", WARN, "已跳过 (--skip-can)")
    check_camera(args.device)
    if args.fps_check:
        devs = [d.strip() for d in args.devices.split(",") if d.strip()]
        check_camera_fps(devs, args.fps_seconds, args.min_fps)
    check_encoder()
    check_ports([7000, 7001])
    check_ws_port(8443)
    check_disk()
    check_key()

    width = max(len(r[0]) for r in results) + 2
    print("\n========== 远程驾驶车端自检 ==========")
    for name, status, detail in results:
        print("%-6s %-*s %s" % (status, width, name, detail))
    fails = sum(1 for r in results if r[1] == FAIL)
    warns = sum(1 for r in results if r[1] == WARN)
    print("--------------------------------------")
    print("FAIL=%d WARN=%d  %s" % (fails, warns, "可进入联调" if fails == 0 else "存在阻断项"))
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
