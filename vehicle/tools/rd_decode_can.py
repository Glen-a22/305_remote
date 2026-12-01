#!/usr/bin/env python3
"""rd_decode_can.py —— CAN 报文解码/监视，用于核对协议与现场排障。

用法：
  python3 tools/rd_decode_can.py --iface can0            # 实时监视
  candump -L can0 | python3 tools/rd_decode_can.py -     # 解析 candump 日志
"""

from __future__ import annotations

import argparse
import os
import re
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "rd_remote"))
from rd_remote import can_codec  # noqa: E402

D2R = 3.141592653589793 / 180.0


def print_line(can_id: int, data: bytes, inverted: bool) -> None:
    hexs = " ".join("%02X" % b for b in data)
    if can_id == can_codec.CAN_ID_TX:
        if len(data) >= 6 and data[:2] == bytes([0x01, 0x01]):
            sp, st = struct.unpack_from("<hh", data, 2)
            print("TX 0x001 <- [%s]  cmd  v=%+7.3f m/s  steer=%+7.2f°" % (hexs, sp / 1000.0, st / 100.0))
        elif len(data) >= 3 and data[:2] == bytes([0x01, 0x04]):
            print("TX 0x001 <- [%s]  brake level=0x%02X" % (hexs, data[2]))
        else:
            print("TX 0x001 <- [%s]  (未知子命令)" % hexs)
        return

    st = can_codec.decode_status(can_id, data, inverted)
    if st is not None:
        print("RX 0x%03X -> [%s]  v=%+7.3f m/s  steer=%+7.2f°  batt=%3d%%  flags=0x%02X  estop=%s"
              % (can_id, hexs, st.speed_mps, st.steer_deg, st.battery, st.flags, st.estop))
        return
    print("RX 0x%03X -> [%s]  (其它帧)" % (can_id, hexs))


CANDUMP_LINE = re.compile(r"\((?P<ts>[\d.]+)\)\s+(?P<if>\S+)\s+(?P<id>[0-9A-Fa-f]+)#(?P<data>[0-9A-Fa-f]*)")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("source", nargs="?", default=None, help="接口名，或 - 表示读 stdin(candump -L)")
    ap.add_argument("--iface", default=None, help="接口名（与 source 等价，便于习惯用法）")
    ap.add_argument("--inverted", type=lambda x: x.lower() in ("1", "true", "yes"), default=False,
                    help="estop 极性：默认 0=正常（本车实测：正常 0x00、急停 0x08(bit3)；bit7=0x80 为刹车）")
    ap.add_argument("--limit", type=int, default=0, help="最多打印行数，0=不限")
    args = ap.parse_args()
    args.source = args.iface or args.source or "can0"

    if args.source == "-":
        n = 0
        for line in sys.stdin:
            m = CANDUMP_LINE.search(line.strip())
            if not m:
                continue
            can_id = int(m.group("id"), 16)
            data = bytes.fromhex(m.group("data"))
            print_line(can_id, data, args.inverted)
            n += 1
            if args.limit and n >= args.limit:
                break
        return 0

    import select
    import socket

    sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
    sock.bind((args.source,))
    sock.setblocking(False)
    print("监视 %s，Ctrl-C 退出" % args.source)
    n = 0
    try:
        while True:
            r, _, _ = select.select([sock], [], [], 0.5)
            if not r:
                continue
            raw = sock.recv(16)
            from rd_remote.can_io import CAN_FRAME, CAN_EFF_MASK
            can_id, dlc, data = CAN_FRAME.unpack(raw)
            print_line(can_id & CAN_EFF_MASK, data[:dlc], args.inverted)
            n += 1
            if args.limit and n >= args.limit:
                break
    except KeyboardInterrupt:
        pass
    finally:
        sock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
