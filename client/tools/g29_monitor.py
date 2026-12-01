#!/usr/bin/env python3
"""G29 实车输入测试：轮询操作端 /api/status，检查方向/油门/刹车/死守是否真的进入控制链路。

用法::

    python tools/g29_monitor.py --seconds 120
    python tools/g29_monitor.py --seconds 300 --log logs/g29_test.log

测试期间请依次：
1) 方向盘向左打满、向右打满；
2) 油门踩到底（保持约 1 秒）；
3) 刹车踩到底（保持约 1 秒）；
4) 按住右拨片（默认死守键 button 4）约 2 秒，松开。

只读取状态，不发送任何控制/运动指令 。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
import urllib.request


def get_status(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=3) as r:
        return json.loads(r.read().decode())


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:7100/api/status")
    ap.add_argument("--seconds", type=float, default=120.0)
    ap.add_argument("--log", default=None)
    args = ap.parse_args()

    logf = open(args.log, "w", encoding="utf-8") if args.log else None

    def emit(line: str) -> None:
        print(line, flush=True)
        if logf:
            logf.write(line + "\n")
            logf.flush()

    axis_min: dict[int, float] = {}
    axis_max: dict[int, float] = {}
    buttons_seen: set[int] = set()
    deadman_seen = False
    connected = False
    source_seen = ""
    peak_throttle = 0.0
    peak_brake = 0.0
    samples = 0
    errors = 0

    emit("=== G29 实车输入测试 ===")
    emit("请在 5 分钟内操作：方向盘左/右打满、油门到底、刹车到底、按住右拨片 2 秒")
    emit(f"采集时长 {args.seconds:.0f}s，只读状态，不发运动指令")
    emit("")

    end = time.monotonic() + args.seconds
    next_print = 0.0
    while time.monotonic() < end:
        try:
            st = get_status(args.url)
            samples += 1
        except Exception as e:
            errors += 1
            if errors in (1, 10, 50):
                emit(f"[WARN] 读取状态失败: {e}")
            await asyncio.sleep(0.1)
            continue

        pad = (st.get("local") or {}).get("gamepad") or {}
        local = st.get("local") or {}
        if pad.get("connected"):
            connected = True
        source_seen = local.get("source", source_seen)
        axes = pad.get("axes") or []
        for i, v in enumerate(axes):
            axis_min[i] = min(axis_min.get(i, v), v)
            axis_max[i] = max(axis_max.get(i, v), v)
        for i, v in enumerate(pad.get("buttons") or []):
            if v:
                buttons_seen.add(i)
        if local.get("deadman"):
            deadman_seen = True
        peak_throttle = max(peak_throttle, float(local.get("throttle") or 0))
        peak_brake = max(peak_brake, float(local.get("brake") or 0))

        now = time.monotonic()
        if now >= next_print:
            next_print = now + 1.0
            ax = " ".join(f"A{i}={v:+.2f}" for i, v in enumerate(axes))
            emit(f"[{time.strftime('%H:%M:%S')}] {ax}  油门={peak_throttle*100:3.0f}% "
                 f"刹车={peak_brake*100:3.0f}% 死守={'按住' if local.get('deadman') else '松开'} "
                 f"按键={sorted(buttons_seen) or '-'}")

        await asyncio.sleep(0.1)

    if logf:
        logf.close()

    rng = {i: axis_max[i] - axis_min[i] for i in axis_min}
    wheel_range = rng.get(0, 0)
    thr_range = rng.get(1, 0)
    brk_range = rng.get(2, 0)

    checks = [
        ("G29 已连接", connected, "设备被客户端识别"),
        ("方向盘 A0", wheel_range > 0.5, f"行程 {wheel_range:.2f}（左/右打满应 >0.5）"),
        ("油门 A1", thr_range > 0.3 and peak_throttle > 0.5,
         f"行程 {thr_range:.2f}，峰值油门 {peak_throttle*100:.0f}%"),
        ("刹车 A2", brk_range > 0.3 and peak_brake > 0.5,
         f"行程 {brk_range:.2f}，峰值刹车 {peak_brake*100:.0f}%"),
        ("死守键", deadman_seen, "右拨片（button 4）或空格"),
    ]

    print()
    print("=== 结果 ===")
    bad = 0
    for name, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<10} {detail}")
        bad += 0 if ok else 1
    print(f"按键编号: {sorted(buttons_seen) or '无'}")
    print(f"状态源: {source_seen}，样本 {samples}，读取失败 {errors}")
    print(f"FAIL={bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
