#!/usr/bin/env python3
"""SSH 远程执行小工具（现场联调用）。

密码只从环境变量 ``RD_SSH_PASSWORD`` 读取，不写入磁盘、不出现在命令行参数里。

用法::

    set RD_SSH_PASSWORD=***
    python tools/ssh_exec.py --host 192.168.0.53 --user nvidia --cmd "hostname; ip -4 addr"
    python tools/ssh_exec.py --host 192.168.0.53 --user nvidia --status
    python tools/ssh_exec.py --host 192.168.0.53 --user nvidia --start-sim
"""

from __future__ import annotations

import argparse
import os
import sys
import time

import paramiko

REPO = "/home/nvidia/gk/remote"


def connect(host: str, user: str, port: int = 22) -> paramiko.SSHClient:
    password = os.environ.get("RD_SSH_PASSWORD")
    if not password:
        print("缺少 RD_SSH_PASSWORD 环境变量", file=sys.stderr)
        raise SystemExit(2)
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(host, port=port, username=user, password=password,
              timeout=10, banner_timeout=15, auth_timeout=15, look_for_keys=False,
              allow_agent=False)
    return c


def run(client: paramiko.SSHClient, cmd: str, timeout: float = 60.0) -> tuple[int, str, str]:
    """在登录 shell 里执行（需要 source ROS 环境）。"""
    full = f"bash -lc {shlex_quote(cmd)}"
    stdin, stdout, stderr = client.exec_command(full, timeout=timeout)
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    rc = stdout.channel.recv_exit_status()
    return rc, out, err


def shlex_quote(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"


def show(rc: int, out: str, err: str) -> None:
    if out:
        print(out.rstrip())
    if err:
        print(err.rstrip(), file=sys.stderr)
    print(f"[exit {rc}]", file=sys.stderr)


def main() -> int:
    p = argparse.ArgumentParser(description="SSH 远程执行（密码取自 RD_SSH_PASSWORD）")
    p.add_argument("--host", default="192.168.0.53")
    p.add_argument("--user", default="nvidia")
    p.add_argument("--port", type=int, default=22)
    p.add_argument("--cmd", help="要执行的命令（bash -lc）")
    p.add_argument("--status", action="store_true", help="查看车端进程/端口/日志")
    p.add_argument("--start-sim", action="store_true", help="后台启动车端（backend=sim，不碰 CAN）")
    p.add_argument("--start-real", action="store_true", help="后台启动车端（socketcan + can0）")
    p.add_argument("--stop", action="store_true", help="停止车端 rd_* 进程")
    args = p.parse_args()

    client = connect(args.host, args.user, args.port)
    try:
        if args.cmd:
            show(*run(client, args.cmd))

        if args.status:
            cmd = (f"echo '--- host ---'; hostname; uptime; "
                   f"echo '--- screen ---'; screen -ls 2>/dev/null | grep -E '\\.rd' || echo 'no rd screen'; "
                   f"echo '--- ports ---'; ss -lunp 2>/dev/null | grep -E ':7000|:7001' || echo 'no 7000/7001'; "
                   f"ss -ltnp 2>/dev/null | grep -E ':8443' || echo 'no 8443'; "
                   f"echo '--- nodes ---'; source /opt/ros/humble/setup.bash 2>/dev/null; "
                   f"source {REPO}/install/setup.bash 2>/dev/null; timeout 8 ros2 node list 2>/dev/null || true; "
                   f"echo '--- launch log ---'; tail -n 25 /tmp/rd_launch.log 2>/dev/null || echo 'no log'")
            show(*run(client, cmd, timeout=40))

        if args.start_sim or args.start_real:
            backend = "sim" if args.start_sim else "socketcan"
            # 先单独一条命令清理旧实例：这条命令的命令行里只有 [r]os2，不会匹配到自己。
            run(client, "pkill -f '[r]os2 launch rd_remote' 2>/dev/null || true", timeout=10)
            time.sleep(1)
            if backend == "socketcan":
                pre = "echo '--- can0 ---'; ip -details link show can0 2>/dev/null | head -3 || true; "
            else:
                pre = ""
            cmd = (
                f"screen -dmS rd bash -lc \"cd {REPO} && "
                f"source /opt/ros/humble/setup.bash && source install/setup.bash && {pre}"
                f"exec ros2 launch rd_remote rd.launch.py backend:={backend} "
                f"> /tmp/rd_launch.log 2>&1\"; sleep 1; "
                f"screen -ls 2>/dev/null | grep -E '\\.rd' || true; echo STARTED_SCREEN"
            )
            rc, out, err = run(client, cmd, timeout=30)
            show(rc, out, err)
            print("等待车端节点起来…", file=sys.stderr)
            time.sleep(8)
            show(*run(client, "ss -lunp 2>/dev/null | grep -E ':7000|:7001' || echo 'no 7000/7001 yet'"))
            show(*run(client, "tail -n 20 /tmp/rd_launch.log 2>/dev/null || true"))

        if args.stop:
            show(*run(client, "screen -S rd -X quit 2>/dev/null || true; sleep 1; "
                              "bash " + REPO + "/tools/rd_stop.sh 2>/dev/null || true; "
                              "pkill -f '[r]d_can' 2>/dev/null || true; "
                              "pkill -f '[r]d_safety' 2>/dev/null || true; "
                              "pkill -f '[r]d_ctrl_gw' 2>/dev/null || true; "
                              "pkill -f '[r]d_telemetry' 2>/dev/null || true; "
                              "pkill -f '[r]d_video' 2>/dev/null || true; "
                              "pkill -f '[r]os2 launch rd_remote' 2>/dev/null || true; "
                              "sleep 1; ss -lunp 2>/dev/null | grep -E ':7000|:7001' || echo stopped"))
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
