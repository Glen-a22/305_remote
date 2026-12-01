#!/usr/bin/env python3
"""rd_video_probe.py —— 视频链路命令行探针（不依赖浏览器）。

验证：WS 可达、hello 可解析、AVCC 可解出 SPS/PPS、帧率/码率/关键帧间隔正常。

用法：
  python3 tools/rd_video_probe.py --host 127.0.0.1 --seconds 5
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import struct
import time


def parse_avcc(avcc: bytes) -> str:
    """返回可读的 SPS/PPS 摘要，用于确认描述符正确。"""
    if len(avcc) < 7:
        return "avcc 过短"
    prof, compat, level = avcc[1], avcc[2], avcc[3]
    num_sps = avcc[5] & 0x1F
    return "profile=0x%02X compat=0x%02X level=0x%02X sps=%d codec=avc1.%02X%02X%02X" % (
        prof, compat, level, num_sps, prof, compat, level)


async def run(host: str, port: int, seconds: float, request_idr: bool) -> int:
    import websockets

    # IPv6 字面量必须用方括号：ws://[2408:...]:8443
    h = "[%s]" % host if ":" in host and not host.startswith("[") else host
    url = "ws://%s:%d" % (h, port)
    print("连接 %s ..." % url)
    try:
        async with websockets.connect(url, max_queue=8) as ws:
            t0 = time.time()
            n = 0
            total = 0
            keys = 0
            first_key = None
            seqs = []
            hello = None
            announced_idr = False

            while time.time() - t0 < seconds:
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=3.0)
                except asyncio.TimeoutError:
                    print("错误：3s 内没有收到任何数据")
                    return 1

                if isinstance(msg, str):
                    hello = json.loads(msg)
                    avcc = base64.b64decode(hello.get("avcc") or "")
                    print("hello: %dx%d@%d codec=%s" % (
                        hello["width"], hello["height"], hello["fps"], hello["codec"]))
                    print("       %s" % parse_avcc(avcc))
                    continue

                magic, ver, flags, rsvd, seq, pts = struct.unpack_from("<BBBBIQ", msg, 0)
                if magic != ord("V"):
                    print("错误：帧头 magic 非法 0x%02X" % magic)
                    return 1

                is_key = bool(flags & 1)
                if first_key is None:
                    first_key = is_key
                if n == 0 and not is_key and request_idr and not announced_idr:
                    await ws.send(json.dumps({"type": "idr"}))
                    announced_idr = True
                n += 1
                total += len(msg)
                keys += 1 if is_key else 0
                seqs.append(seq)

            if n == 0:
                print("错误：只收到 hello，没有视频帧")
                return 1

            dt = time.time() - t0
            gaps = sum(1 for a, b in zip(seqs, seqs[1:]) if b != a + 1)
            print("------------------------------------------")
            print("帧数      : %d (%.1f fps)" % (n, n / dt))
            print("平均帧长  : %d B" % (total // n))
            print("码率      : %.2f Mbps" % (total * 8 / dt / 1e6))
            print("关键帧    : %d (间隔约 %.1f s)" % (keys, dt / keys if keys else 0))
            print("首帧 IDR  : %s" % first_key)
            print("seq 断点  : %d" % gaps)
            ok = (n / dt) > 20 and keys >= 1 and (total * 8 / dt / 1e6) > 0.3
            print("结论      : %s" % ("PASS" if ok else "FAIL"))
            return 0 if ok else 1
    except ConnectionRefusedError:
        print("错误：连接被拒绝，确认 rd_video 已启动且端口为 %d" % port)
        return 2
    except Exception as exc:  # noqa: BLE001
        print("错误：%s" % exc)
        return 2


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8443)
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--no-idr", action="store_true", help="不主动请求关键帧")
    args = ap.parse_args()
    return asyncio.run(run(args.host, args.port, args.seconds, not args.no_idr))


if __name__ == "__main__":
    raise SystemExit(main())
