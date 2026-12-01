#!/usr/bin/env python3
"""rd_fake_chassis.py —— 在 vcan0 上伪装成底盘，用于不接实车时的 socketcan 联调。

用法：
  sudo modprobe vcan && sudo ip link add dev vcan0 type vcan && sudo ip link set up vcan0
  python3 tools/rd_fake_chassis.py --iface vcan0

它会：
  - 监听 0x001，解析速度/转角/刹车；
  - 以 50 Hz 发出 0x010 状态帧（02 02 | speed | angle | battery | flags）；
  - 3 秒收不到指令自动把速度降到 0（模拟"CAN 静默自停"，便于验证看门狗）；
  - 收到 01 04 刹车帧时立即零速。

注意：本工具只用于 vcan，绝不应对真实 can0 使用。
"""

from __future__ import annotations

import argparse
import os
import struct
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "rd_remote"))
from rd_remote.can_io import CAN_FRAME, CAN_EFF_MASK  # noqa: E402

import select  # noqa: E402
import socket  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iface", default="vcan0")
    ap.add_argument("--battery", type=int, default=87)
    ap.add_argument("--flags", type=lambda x: int(x, 0), default=0x08)
    ap.add_argument("--accel", type=float, default=1.0, help="m/s^2")
    ap.add_argument("--timeout", type=float, default=3.0, help="指令超时自停秒数")
    args = ap.parse_args()

    if args.iface == "can0":
        print("拒绝在真实 can0 上运行仿真底盘。请使用 vcan0。")
        return 2

    sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
    sock.bind((args.iface,))
    sock.setblocking(False)
    print("仿真底盘已启动 iface=%s battery=%d flags=0x%02X" % (args.iface, args.battery, args.flags))

    speed = 0.0
    steer_deg = 0.0
    estop = False
    last_cmd = 0.0
    dt = 0.02
    next_tx = time.monotonic()

    try:
        while True:
            now = time.monotonic()
            r, _, _ = select.select([sock], [], [], 0.002)
            if r:
                raw = sock.recv(CAN_FRAME.size)
                can_id, dlc, data = CAN_FRAME.unpack(raw)
                can_id &= CAN_EFF_MASK
                data = data[:dlc]
                if can_id == 0x001 and len(data) >= 6:
                    if data[0] == 0x01 and data[1] == 0x04:
                        estop = data[2] >= 0xFF
                        speed = 0.0
                        print("刹车帧 level=0x%02X estop=%s" % (data[2], estop))
                    elif data[0] == 0x01 and data[1] == 0x01:
                        sp, st = struct.unpack_from("<hh", data, 2)
                        target = sp / 1000.0
                        steer_deg = st / 100.0
                        last_cmd = now
                        if abs(target - speed) > 0.001:
                            speed = target
                        print("cmd v=%+.3f m/s steer=%+.2f°" % (target, steer_deg))

            if last_cmd and (now - last_cmd) > args.timeout:
                if speed != 0.0:
                    print("指令超时 %.1fs，仿真底盘自停" % args.timeout)
                speed = 0.0

            if now >= next_tx:
                next_tx += dt
                payload = struct.pack("<hh", int(speed * 1000), int(steer_deg * 100))
                data = bytes([0x02, 0x02]) + payload + bytes([args.battery, args.flags])
                sock.send(CAN_FRAME.pack(0x010, 8, data))
    except KeyboardInterrupt:
        print("\n退出")
    finally:
        sock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
