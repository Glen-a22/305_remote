"""端到端集成测试：本机假车端 ←→ 操作端（UDP + 状态机 + UI 网关）。

覆盖：遥测握手 → 死守+接管 → REMOTE → 油门生效 → 松死守停车 → 回 IDLE → 急停锁存。
使用独立端口（17000/17001/17100），不影响本机正在运行的真实实例。
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import mock_vehicle  # noqa: E402
from rdhost import protocol as P  # noqa: E402
from rdhost.app import HostApp  # noqa: E402
from rdhost.config import load_config  # noqa: E402


async def wait_until(pred, timeout: float, what: str, interval: float = 0.02) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if pred():
            return
        await asyncio.sleep(interval)
    raise AssertionError(f"等待超时: {what}")


def test_full_stack(tmp_path: Path) -> None:
    asyncio.run(_run(tmp_path))


async def _run(tmp_path: Path) -> None:
    cfg = load_config(ROOT / "config" / "host.yaml")
    cfg.vehicle.host = "127.0.0.1"
    cfg.vehicle.control_port = 17000
    cfg.vehicle.telemetry_port = 17001
    cfg.vehicle.video_url = "ws://127.0.0.1:18443"
    cfg.video.enabled = False
    cfg.input.gamepad.enabled = False
    cfg.input.source = "keyboard"
    cfg.ui.port = 17100
    cfg.ui.open_browser = False
    cfg.logging.level = "ERROR"
    cfg.logging.dir = str(tmp_path)
    cfg.logging.flight_recorder = False

    args = mock_vehicle.build_parser().parse_args([])
    args.host = "127.0.0.1"
    args.ctrl_port = 17000
    args.telemetry_port = 17001
    args.video = False
    args.auto_reset_fault_after = 0.0
    veh = mock_vehicle.MockVehicle(args)
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: veh, local_addr=("127.0.0.1", 17000))
    mock_tasks = [asyncio.create_task(veh.chassis_loop()),
                  asyncio.create_task(veh.telemetry_loop())]

    app = HostApp(cfg)
    app.setup_logging()
    app_task = asyncio.create_task(app.run())
    try:
        await wait_until(lambda: app.link.telemetry_ok, 5, "遥测握手")
        await wait_until(lambda: app.link.telemetry is not None
                         and app.link.telemetry.state == P.STATE_IDLE, 3, "车端 IDLE")
        assert app.control.phase.value == "MONITOR"

        # 挂前进挡 + 接管
        app.inputs.set_gear("forward")
        await wait_until(lambda: app.last_input.deadman, 2, "挡位使能")
        ok, msg = app.control.request_arm(app.last_input)
        assert ok, msg
        await wait_until(lambda: app.control.phase.value == "DRIVING", 5, "车端进入 REMOTE")
        assert app.link.telemetry.state == P.STATE_REMOTE

        # 油门生效（键盘回退）
        app.inputs.set_key("w", True)
        await wait_until(lambda: veh.speed_mmps > 300, 5, "假车端加速")
        await wait_until(lambda: app.link.telemetry.speed_mmps > 200, 3, "遥测回读速度")
        ts = app.control.tx_times.items[-10:]
        hz = (len(ts) - 1) / (ts[-1] - ts[0]) if len(ts) > 1 and ts[-1] > ts[0] else 0
        assert hz > 40, f"行驶中发送频率异常: {hz:.1f}Hz"

        # 松油门 + 回空挡 → 保持 REMOTE、速度归零（不自动退出）
        app.inputs.set_key("w", False)
        app.inputs.set_gear("neutral")
        await asyncio.sleep(0.8)
        assert app.control.phase.value == "DRIVING"
        assert app.link.telemetry.state == P.STATE_REMOTE
        await wait_until(lambda: veh.speed_mmps == 0, 5, "空挡零速")

        # 显式退出接管 → IDLE
        ok, msg = app.control.request_disarm()
        assert ok, msg
        await wait_until(lambda: app.control.phase.value == "MONITOR", 6, "退出完成")
        await wait_until(lambda: veh.state == P.STATE_IDLE, 8, "假车端回 IDLE")
        await wait_until(lambda: app.link.telemetry.state == P.STATE_IDLE, 3, "遥测回读 IDLE")
        assert veh.speed_mmps == 0

        # 急停
        app.inputs.set_gear("forward")
        await wait_until(lambda: app.last_input.deadman, 2, "挡位恢复")
        ok, msg = app.control.request_arm(app.last_input)
        assert ok, msg
        await wait_until(lambda: app.control.phase.value == "DRIVING", 5, "二次接管")
        app.control.estop()
        await wait_until(lambda: veh.state == P.STATE_FAULT, 3, "车端 FAULT")
        assert app.control.fault_latched
        assert app.control.phase.value == "ESTOPPED"

        # UI 网关
        await wait_until(lambda: (app.hub.latest_status.get("vehicle") or {}).get("state") == P.STATE_FAULT,
                         2, "状态广播 FAULT")
        async with aiohttp.ClientSession() as session:
            async with session.get("http://127.0.0.1:17100/api/health") as resp:
                assert resp.status == 200
                body = await resp.json()
                assert body["ok"] is True
            async with session.get("http://127.0.0.1:17100/api/status") as resp:
                st = await resp.json()
                assert st["vehicle"]["state"] == P.STATE_FAULT
                assert st["local"]["phase"] == "ESTOPPED"
                assert st["local"]["calib"] is None  # 手柄禁用
    finally:
        app_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await app_task
        for t in mock_tasks:
            t.cancel()
        await asyncio.gather(*mock_tasks, return_exceptions=True)
        transport.close()
