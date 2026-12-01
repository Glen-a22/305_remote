#!/usr/bin/env python3
"""G29 实车动作测试监视器（操作员用 G29 驾驶，本脚本只观察 + 超速急停）。

- 20Hz 采样客户端 /api/status，写 logs/field_test.csv
- 速度 > 0.6 m/s 自动发软急停（看门狗）
- 结束时输出 PASS/FAIL 摘要到 logs/field_test_summary.txt 和 stdout

用法::

    python tools/field_monitor.py --seconds 300
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
MAX_SPEED_MMPS = 600


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:7100")
    ap.add_argument("--seconds", type=float, default=300.0)
    ap.add_argument("--csv", default=str(ROOT / "logs" / "field_test.csv"))
    ap.add_argument("--summary", default=str(ROOT / "logs" / "field_test_summary.txt"))
    args = ap.parse_args()

    ws_url = args.url.replace("http://", "ws://") + "/ws"
    status_url = args.url + "/api/status"
    csv_path = Path(args.csv)
    csv_path.parent.mkdir(parents=True, exist_ok=True)

    st: dict = {}
    states: list[str] = []
    max_speed = 0
    max_steer = 0
    max_throttle = 0.0
    faults: set[int] = set()
    reached_remote = False
    deadman_seen = False
    watchdog = False
    samples = 0

    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(ws_url) as ws:
            async def reader() -> None:
                async for m in ws:
                    if m.type == aiohttp.WSMsgType.TEXT:
                        o = json.loads(m.data)
                        if o.get("type") == "status":
                            st.clear()
                            st.update(o)
            rt = asyncio.create_task(reader())
            await asyncio.sleep(1.0)
            if not st:
                print("无法从客户端读取状态，先启动 start_zt.bat")
                return 2

            print(f"监视开始，{args.seconds:.0f}s；CSV: {csv_path}")
            print("操作顺序：按住右拨片 → 点“接管” → 轻踩油门(0.2~0.4m/s) → 小幅转向 → 松油门 → 松死守")

            with csv_path.open("w", encoding="utf-8") as fh:
                fh.write("t,state,phase,speed_mmps,steer_cdeg,throttle,brake,deadman,fault_bits,source\n")
                end = time.monotonic() + args.seconds
                last_state = ""
                while time.monotonic() < end:
                    try:
                        async with session.get(status_url, timeout=3) as resp:
                            st = await resp.json()
                        samples += 1
                    except Exception:
                        await asyncio.sleep(0.1)
                        continue
                    v = st.get("vehicle") or {}
                    loc = st.get("local") or {}
                    name = v.get("state_name", "?")
                    speed = v.get("speed_mmps", 0)
                    steer = v.get("steer_cdeg", 0)
                    bit = v.get("fault_bits", 0)
                    max_speed = max(max_speed, abs(speed))
                    max_steer = max(max_steer, abs(steer))
                    if loc.get("source") == "gamepad" and loc.get("deadman"):
                        deadman_seen = True
                    max_throttle = max(max_throttle, float(loc.get("throttle") or 0))
                    if name == "REMOTE":
                        reached_remote = True
                    if bit:
                        faults.add(bit)
                    if name != last_state:
                        print(f"[{time.strftime('%H:%M:%S')}] 状态 {last_state or '-'} -> {name}")
                        last_state = name
                        states.append(name)
                    fh.write("%.3f,%s,%s,%d,%d,%.3f,%.3f,%d,0x%04X,%s\n" % (
                        time.monotonic(), name, loc.get("phase", ""), speed, steer,
                        float(loc.get("throttle") or 0), float(loc.get("brake") or 0),
                        1 if loc.get("deadman") else 0, bit, loc.get("source", "")))
                    if abs(speed) > MAX_SPEED_MMPS and not watchdog:
                        watchdog = True
                        print("!! 超速看门狗：发送软急停")
                        await ws.send_json({"cmd": "estop"})
                    await asyncio.sleep(0.05)

            rt.cancel()

    v = st.get("vehicle") or {}
    final_state = v.get("state_name", "?")
    final_speed = v.get("speed_mmps", 0)
    ok = (reached_remote and max_speed > 100 and max_steer > 100
          and not faults and not watchdog
          and final_state == "IDLE" and final_speed == 0)

    lines = [
        "=== G29 实车动作测试 ===",
        f"样本: {samples}",
        f"状态序列: {' -> '.join(states)}",
        f"到达 REMOTE: {reached_remote}",
        f"游戏手柄死守: {deadman_seen}",
        f"峰值速度: {max_speed} mm/s",
        f"峰值转角: {max_steer} cdeg",
        f"峰值油门: {max_throttle*100:.0f}%",
        f"故障位: {[hex(x) for x in sorted(faults)] or '无'}",
        f"看门狗触发: {watchdog}",
        f"结束状态: {final_state} speed={final_speed}",
        f"RESULT: {'PASS' if ok else 'FAIL'}",
    ]
    text = "\n".join(lines)
    print(text)
    Path(args.summary).write_text(text, encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
