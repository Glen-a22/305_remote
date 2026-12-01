#!/usr/bin/env python3
"""联通测试（预检）：只读、安全，不产生任何运动指令。

做的事：
1. 校验配置与会话密钥格式；
2. 检查本机能否绑定遥测端口 7001；
3. 以 10Hz 发送**零速、flags=0、mode=0** 的控制心跳（车端据此学到本机地址后才会回遥测），
   同时发 5Hz 探针；统计遥测/应答、RTT、鉴权失败、车端状态；
4. 连车端 WS 8443，读 hello 并在 2 秒内统计视频帧率；
5. 输出 PASS/WARN/FAIL 结论和下一步建议。

用法::

    python tools/preflight.py                      # 用 config/host.yaml
    python tools/preflight.py --host 172.22.90.99
    python tools/preflight.py --config config/mock.yaml
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import random
import socket
import sys
import time
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import aiohttp  # noqa: E402

from rdhost import protocol as P  # noqa: E402
from rdhost.config import Config, load_config  # noqa: E402

RESULTS: list[tuple[str, str, str]] = []  # (level, name, detail)


def add(level: str, name: str, detail: str = "") -> None:
    RESULTS.append((level, name, detail))
    icon = {"PASS": "PASS", "WARN": "WARN", "FAIL": "FAIL", "INFO": "INFO"}[level]
    print(f"  [{icon}] {name}" + (f"  {detail}" if detail else ""), flush=True)


def local_egress_ip(host: str) -> Optional[str]:
    """到目标的本地出口 IP（不需要真的发包）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 9))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def tcp_open(host: str, port: int, timeout: float = 1.2) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def same_subnet(a: str, b: str) -> bool:
    try:
        ia, ib = ipaddress.ip_address(a), ipaddress.ip_address(b)
    except ValueError:
        return False
    if ia.version != 4 or ib.version != 4:
        return False
    return str(ia).rsplit(".", 1)[0] == str(ib).rsplit(".", 1)[0]


class Probe(asyncio.DatagramProtocol):
    def __init__(self, cfg: Config, key: bytes):
        self.cfg = cfg
        self.key = key
        self.transport: Optional[asyncio.DatagramTransport] = None
        self.telemetry: Optional[P.Telemetry] = None
        self.telemetry_at = 0.0
        self.telemetry_count = 0
        self.acks = 0
        self.auth_fail = 0
        self.malformed = 0
        self.rtt = 0.0
        self.probe_seq = 0
        self.pending: dict[int, float] = {}
        self.last_peer = ""

    def connection_made(self, transport) -> None:  # type: ignore[override]
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr) -> None:  # type: ignore[override]
        self.last_peer = f"{addr[0]}:{addr[1]}"
        try:
            hdr = P.parse_header(data)
            if hdr.msg_type == P.TYPE_TELEMETRY:
                tel = P.parse_telemetry(data, self.key, self.cfg.vehicle.session_id)
                self.telemetry = tel
                self.telemetry_at = time.monotonic()
                self.telemetry_count += 1
            elif hdr.msg_type == P.TYPE_PROBE_ACK:
                ack = P.parse_probe_ack(data, self.key, self.cfg.vehicle.session_id)
                sent = self.pending.pop(ack.probe_seq, None)
                if sent:
                    self.rtt = self.rtt * 0.7 + (time.monotonic() - sent) * 1000 * 0.3
                    self.acks += 1
        except P.ProtocolError:
            self.auth_fail += 1


async def check_udp(cfg: Config, key: bytes, seconds: float) -> Probe:
    loop = asyncio.get_running_loop()
    probe = Probe(cfg, key)
    try:
        await loop.create_datagram_endpoint(
            lambda: probe, local_addr=("0.0.0.0", cfg.vehicle.telemetry_port),
            family=socket.AF_INET)
    except OSError as e:
        add("FAIL", f"绑定本机 UDP {cfg.vehicle.telemetry_port}", f"{e}")
        add("INFO", "处理", "已有操作端在运行？先关闭它；或端口被其他程序占用")
        return probe
    add("PASS", f"绑定本机 UDP {cfg.vehicle.telemetry_port}", "收遥测/探针应答")

    seq = random.randint(1_000_000, 9_000_000)  # 必须是随机大数，否则车端按回退序号丢弃
    fseq = random.randint(1_000_000, 9_000_000)
    deadline = time.monotonic() + seconds
    last_heartbeat = 0.0
    last_probe = 0.0
    while time.monotonic() < deadline:
        now = time.monotonic()
        if now - last_heartbeat >= 0.1:
            seq = (seq + 1) & 0xFFFFFFFF
            fseq = (fseq + 1) & 0xFFFFFFFF
            frame = P.Frame(fseq, P.mono_ms(), 0, 0, 0, 0)  # 零速、无 flags、mode=0
            pkt = P.build_control(key, cfg.vehicle.session_id, seq, frame)
            try:
                assert probe.transport is not None
                probe.transport.sendto(pkt, (cfg.vehicle.host, cfg.vehicle.control_port))
            except OSError as e:
                add("FAIL", "UDP 发送", str(e))
                break
            last_heartbeat = now
        if now - last_probe >= 0.2:
            probe_seq = probe.probe_seq
            probe.probe_seq = (probe.probe_seq + 1) & 0xFFFFFFFF
            pkt = P.build_probe(key, cfg.vehicle.session_id, seq, probe_seq, P.mono_ms())
            try:
                assert probe.transport is not None
                probe.transport.sendto(pkt, (cfg.vehicle.host, cfg.vehicle.control_port))
                probe.pending[probe_seq] = time.monotonic()
            except OSError:
                pass
            last_probe = now
        await asyncio.sleep(0.02)

    if probe.transport:
        probe.transport.close()

    if probe.telemetry_count == 0:
        add("FAIL", "收到车端遥测", f"{seconds:.0f}s 内 0 帧")
        add("INFO", "排查顺序", "① 车端是否已 ros2 launch ② 端口 7000/7001 ③ 本机防火墙 UDP 7001 "
                              "④ 本机到车端的网络路径 ⑤ 会话号/密钥")
    else:
        tel = probe.telemetry
        age = (time.monotonic() - probe.telemetry_at) * 1000
        rate = probe.telemetry_count / seconds
        add("PASS", "收到车端遥测",
            f"{probe.telemetry_count} 帧（{rate:.1f}Hz） 最近 {age:.0f}ms 前 对端 {probe.last_peer}")
        add("INFO", "车端状态",
            f"state={tel.state_name} battery={tel.battery}% can_age={tel.can_age_ms}ms "
            f"fault=0x{tel.fault_bits:04x} speed={tel.speed_mps:+.2f}m/s")
        if tel.can_age_ms > 300:
            add("WARN", "底盘回读超时", f"{tel.can_age_ms}ms > 300ms（can0 未起或底盘未上电）")
        else:
            add("PASS", "底盘回读", f"{tel.can_age_ms}ms")
    if probe.auth_fail:
        add("FAIL", "HMAC/会话校验", f"{probe.auth_fail} 个包校验失败（密钥或会话号不一致）")
    else:
        add("PASS", "HMAC/会话校验", "无失败")
    if probe.acks:
        add("PASS", "探针 RTT", f"{probe.rtt:.1f} ms（{probe.acks} 个应答）")
    else:
        add("WARN", "探针 RTT", "无应答（车端可能未起探针处理，不影响控制）")
    return probe


async def check_video(cfg: Config, seconds: float = 3.0) -> None:
    if not cfg.video.enabled:
        add("INFO", "视频", "配置已禁用，跳过")
        return
    url = cfg.vehicle.video_url
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=4.0)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.ws_connect(url, heartbeat=5.0, max_msg_size=8 << 20) as ws:
                hello = None
                frames = 0
                first_seq = None
                last_seq = None
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    try:
                        msg = await asyncio.wait_for(ws.receive(), timeout=max(0.1, deadline - time.monotonic()))
                    except asyncio.TimeoutError:
                        break
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        try:
                            obj = json.loads(msg.data)
                        except ValueError:
                            continue
                        if obj.get("type") == "hello":
                            hello = obj
                    elif msg.type == aiohttp.WSMsgType.BINARY:
                        if len(msg.data) >= 16 and msg.data[0] == 0x56:
                            frames += 1
                            seq = int.from_bytes(msg.data[4:8], "little")
                            first_seq = seq if first_seq is None else first_seq
                            last_seq = seq
                if hello is None:
                    add("FAIL", "视频握手 hello", "连上但未收到 hello JSON")
                else:
                    add("PASS", "视频握手 hello",
                        f"{hello.get('width')}x{hello.get('height')}@{hello.get('fps')} "
                        f"codec={hello.get('codec')} avcc={'有' if hello.get('avcc') else '无'}")
                    if frames == 0:
                        add("FAIL", "视频帧", f"{seconds:.0f}s 内 0 帧")
                    else:
                        gap = (last_seq - first_seq) if (last_seq is not None and first_seq is not None) else 0
                        add("PASS", "视频帧", f"{frames} 帧（{frames/seconds:.1f}fps） seq 断点={max(0, gap - frames + 1)}")
    except asyncio.TimeoutError:
        add("FAIL", "视频连接", f"{url} 连接超时")
    except Exception as e:
        add("FAIL", "视频连接", f"{url} {type(e).__name__}: {e}")


async def main_async(args: argparse.Namespace) -> int:
    print("\n=== 远程驾驶 · 联通预检（只发零速心跳，不会让车动） ===\n")
    try:
        cfg = load_config(args.config)
    except Exception as e:
        print(f"配置加载失败: {e}", file=sys.stderr)
        return 2
    if args.host:
        cfg.vehicle.host = args.host
    if args.port:
        cfg.vehicle.control_port = args.port
        cfg.vehicle.telemetry_port = args.port + 1
    if args.key:
        cfg.vehicle.session_key = args.key
    if args.session:
        cfg.vehicle.session_id = args.session
    if args.video:
        cfg.vehicle.video_url = args.video
    if args.no_video:
        cfg.video.enabled = False

    print(f"目标: {cfg.vehicle.host}:{cfg.vehicle.control_port}  遥测端口 {cfg.vehicle.telemetry_port}  "
          f"视频 {cfg.vehicle.video_url}")
    print(f"配置: {cfg.path}\n")

    add("INFO", "解析会话密钥", f"session_id={cfg.vehicle.session_id} key_len={len(cfg.vehicle.session_key)}")
    if cfg.vehicle.session_key == P.DEFAULT_KEY_TEXT:
        add("WARN", "会话密钥", "仍是默认值（联调可用，上线前必须更换）")

    egress = local_egress_ip(cfg.vehicle.host)
    if egress:
        add("INFO", "本机出口 IP", f"{egress} → {cfg.vehicle.host}")
    else:
        add("WARN", "本机出口 IP", "无路由（检查网络/网卡）")

    if tcp_open(cfg.vehicle.host, 8443):
        add("PASS", "TCP 8443 已监听", "车端视频节点在跑")
    else:
        add("WARN", "TCP 8443 未监听", "rd_video 未启动或未开 video（会只影响视频，不影响控制）")

    # ICMP 只作参考
    if not args.no_ping:
        import subprocess
        try:
            out = subprocess.run(["ping", "-n", "1", "-w", "1500", cfg.vehicle.host],
                                 capture_output=True, text=True, timeout=4)
            if "TTL=" in out.stdout or "ttl=" in out.stdout:
                add("PASS", "ICMP 可达", "仅参考：ICMP 通不代表 UDP 7000 通")
            else:
                add("WARN", "ICMP 不可达", "ZeroTier 未连/车端离线/被禁 ping；继续测 UDP")
        except Exception:
            pass

    probe = await check_udp(cfg, P.parse_key(cfg.vehicle.session_key), args.seconds)
    await check_video(cfg, 3.0)

    print("\n=== 结论 ===")
    fails = [r for r in RESULTS if r[0] == "FAIL"]
    warns = [r for r in RESULTS if r[0] == "WARN"]
    if fails:
        print(f"存在 {len(fails)} 项 FAIL、{len(warns)} 项 WARN，先解决 FAIL 再进 UI。")
        print("\n下一步：")
        if any("遥测" in f[1] for f in fails):
            if egress and same_subnet(egress, cfg.vehicle.host):
                print(f"  你与车端在同一网段（本机 {egress} → 车端 {cfg.vehicle.host}），"
                      f"网络是通的，最可能是车端远程驾驶栈没启动：")
                print("  1) 车端执行：")
                print("       cd /home/nvidia/gk/remote")
                print("       source /opt/ros/humble/setup.bash && source install/setup.bash")
                print("       ros2 launch rd_remote rd.launch.py")
                print("     台架无底盘时用：ros2 launch rd_remote rd.launch.py backend:=sim")
                print("  2) 车端确认端口：ss -lunp | grep -E ':7000|:7001'")
            else:
                print("  1) 确认车端进程在跑：ros2 launch rd_remote rd.launch.py")
                print("  2) 确认本机网络与车端互通（ZeroTier 需 online=True 且有 172.22.x.x 地址）")
                print("  3) Windows 防火墙放行 UDP 7001（管理员）：")
                print("     netsh advfirewall firewall add rule name=\"RD-UDP-7001\" dir=in action=allow protocol=UDP localport=7001")
            print("  4) 核对 session_id / session_key 与车端一致")
        if any("视频" in f[1] for f in fails):
            print("  - 车端 rd_video 是否启动、8443 是否可达：python tools/preflight.py --no-video 先排除 UDP 问题")
        return 1
    print(f"全部关键项通过（{len(warns)} 项 WARN 可接受）。可以启动操作端：start.bat")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="远程驾驶联通预检（零速心跳，安全）")
    p.add_argument("--config", default=str(ROOT / "config" / "host.yaml"))
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--key")
    p.add_argument("--session", type=int)
    p.add_argument("--video")
    p.add_argument("--seconds", type=float, default=6.0, help="UDP 观察时长")
    p.add_argument("--no-video", action="store_true")
    p.add_argument("--no-ping", action="store_true")
    return asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
