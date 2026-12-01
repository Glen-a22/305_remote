#!/usr/bin/env python3
"""排挡杆按键采集：只轮询客户端状态，记录按键按下/松开的变化。

用法::
    python tools/shifter_capture.py --seconds 120

测试时请依次：1挡 → 2挡 → 3挡 → 4挡 → 5挡 → 6挡 → 倒挡 → 空挡，
每个位置停留约 1.5 秒。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:7100")
    ap.add_argument("--seconds", type=float, default=120.0)
    ap.add_argument("--csv", default=str(ROOT / "logs" / "shifter_test.csv"))
    args = ap.parse_args()

    path = Path(args.csv)
    path.parent.mkdir(parents=True, exist_ok=True)
    prev: set[int] = set()
    t0 = time.monotonic()

    async with aiohttp.ClientSession() as session:
        with path.open("w", encoding="utf-8") as fh:
            fh.write("t,pressed_buttons\n")
            end = time.monotonic() + args.seconds
            while time.monotonic() < end:
                try:
                    async with session.get(args.url + "/api/status", timeout=3) as resp:
                        st = await resp.json()
                except Exception:
                    await asyncio.sleep(0.1)
                    continue
                pad = (st.get("local") or {}).get("gamepad") or {}
                pressed = {i for i, v in enumerate(pad.get("buttons") or []) if v}
                if pressed != prev:
                    fh.write("%.3f,%s\n" % (time.monotonic() - t0,
                                            "|".join(str(i) for i in sorted(pressed)) or "-"))
                    fh.flush()
                    prev = pressed
                await asyncio.sleep(0.05)
    print("save:", path)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
