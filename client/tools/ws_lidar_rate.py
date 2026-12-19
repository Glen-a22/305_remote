#!/usr/bin/env python3
"""测车端雷达 WS 实际帧率（5 秒）。"""
import asyncio
import struct
import sys
import time

import aiohttp

URL = sys.argv[1] if len(sys.argv) > 1 else "ws://10.66.0.2:8447"
SECONDS = float(sys.argv[2]) if len(sys.argv) > 2 else 5.0


async def main():
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=5)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.ws_connect(URL, max_msg_size=1 << 20) as ws:
            start = time.monotonic()
            n = 0
            pts = 0
            last_pts = 0
            while time.monotonic() - start < SECONDS:
                msg = await ws.receive()
                if msg.type == aiohttp.WSMsgType.BINARY:
                    n += 1
                    if len(msg.data) >= 8:
                        last_pts = struct.unpack_from("<H", msg.data, 4)[0]
            dt = time.monotonic() - start
            print(f"frames={n} seconds={dt:.2f} rate={n / dt:.2f} Hz points_last={last_pts}")


if __name__ == "__main__":
    asyncio.run(main())
