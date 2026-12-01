#!/usr/bin/env python3
"""踏板轴采集：只轮询客户端状态，记录 A0-A3 原始值与油门/刹车，不打印刷屏。

用法::
    python tools/pedal_capture.py --seconds 120

后台运行后，按顺序：油门踩到底保持 1 秒 → 松开 → 刹车 → 松开 → 离合 → 松开。
结束后看 logs/pedal_summary.txt。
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
    ap.add_argument("--csv", default=str(ROOT / "logs" / "pedal_test.csv"))
    ap.add_argument("--summary", default=str(ROOT / "logs" / "pedal_summary.txt"))
    args = ap.parse_args()

    csv_path = Path(args.csv)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    mins: dict[int, float] = {}
    maxs: dict[int, float] = {}
    thr_max = 0.0
    brk_max = 0.0
    changed: dict[int, int] = {0: 0, 1: 0, 2: 0, 3: 0}

    async with aiohttp.ClientSession() as session:
        with csv_path.open("w", encoding="utf-8") as fh:
            fh.write("t,A0,A1,A2,A3,throttle,brake,deadman\n")
            end = time.monotonic() + args.seconds
            while time.monotonic() < end:
                try:
                    async with session.get(args.url + "/api/status", timeout=3) as resp:
                        st = await resp.json()
                except Exception:
                    await asyncio.sleep(0.1)
                    continue
                pad = (st.get("local") or {}).get("gamepad") or {}
                loc = st.get("local") or {}
                axes = list(pad.get("axes") or [])
                while len(axes) < 4:
                    axes.append(0.0)
                for i in range(4):
                    mins[i] = min(mins.get(i, axes[i]), axes[i])
                    maxs[i] = max(maxs.get(i, axes[i]), axes[i])
                thr = float(loc.get("throttle") or 0)
                brk = float(loc.get("brake") or 0)
                thr_max = max(thr_max, thr)
                brk_max = max(brk_max, brk)
                fh.write("%.3f,%.3f,%.3f,%.3f,%.3f,%.3f,%.3f,%d\n" % (
                    time.monotonic(), axes[0], axes[1], axes[2], axes[3], thr, brk,
                    1 if loc.get("deadman") else 0))
                await asyncio.sleep(0.05)

    lines = ["=== 踏板轴采集 ===", "各轴 min/max："]
    for i in range(4):
        lo = mins.get(i, 0.0)
        hi = maxs.get(i, 0.0)
        lines.append(f"  A{i}: {lo:+.3f} .. {hi:+.3f}   行程 {hi-lo:.3f}")
    lines += [
        f"油门峰值: {thr_max*100:.0f}%",
        f"刹车峰值: {brk_max*100:.0f}%",
    ]
    text = "\n".join(lines)
    Path(args.summary).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
