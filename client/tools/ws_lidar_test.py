#!/usr/bin/env python3
"""PC 侧雷达 WS 联调：连车端 8447，打印 hello 与几帧点数/坐标。"""
import asyncio
import struct
import sys

import aiohttp

URL = sys.argv[1] if len(sys.argv) > 1 else "ws://10.66.0.2:8447"


async def main() -> None:
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=5)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.ws_connect(URL, max_msg_size=1 << 20) as ws:
            got = 0
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    print("TEXT:", msg.data)
                    continue
                if msg.type != aiohttp.WSMsgType.BINARY:
                    print("OTHER:", msg.type)
                    continue
                data = msg.data
                magic, ver, flags, rsvd, n, rsvd2 = struct.unpack("<BBBBHH", data[:8])
                print(f"FRAME {got}: len={len(data)} magic=0x{magic:02X} ver={ver} n={n}")
                pts = [struct.unpack_from("<hhh", data, 8 + k * 6) for k in range(min(6, n))]
                print("  first pts (cm):", pts)
                got += 1
                if got >= 5:
                    break


if __name__ == "__main__":
    asyncio.run(main())
