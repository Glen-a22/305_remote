#!/usr/bin/env python3
"""ZeroTier 体检：说明「加没加进去」和「能不能通」是两件事。

用法::

    python tools/zerotier_check.py
    python tools/zerotier_check.py --network 743993800f86e471

它读当前用户的 ZeroTier 本地 API token（不读管理员 token），只做查询，不修改网络。
"""

from __future__ import annotations

import argparse
import json
import os
import urllib.request
from pathlib import Path

API = "http://127.0.0.1:9993"


def token() -> str:
    for p in (Path(os.environ.get("LOCALAPPDATA", "")) / "ZeroTier" / "authtoken.secret",
              Path(os.environ.get("PROGRAMDATA", "")) / "ZeroTier" / "One" / "authtoken.secret"):
        try:
            return p.read_text(encoding="ascii").strip()
        except OSError:
            continue
    raise SystemExit("找不到 ZeroTier authtoken（服务没装或未运行）")


def get(path: str) -> object:
    req = urllib.request.Request(API + path, headers={"X-ZT1-Auth": token()})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--network", default="743993800f86e471", help="要检查的网络 ID")
    args = ap.parse_args()

    st = get("/status")
    nets = get("/network")
    peers = get("/peer")

    print(f"节点地址 : {st.get('address')}   版本 {st.get('version')}   online={st.get('online')}")
    planets = [p for p in peers if p.get("role") == "PLANET"]
    reachable = [p for p in planets if p.get("latency", -1) >= 0]
    print(f"根节点   : {len(reachable)}/{len(planets)} 可达"
          + ("" if reachable else "  ← 0 表示本机到 ZeroTier 的 UDP 9993/443 出口被封"))

    target = None
    for n in nets:
        mark = "*" if n.get("id") == args.network else " "
        print(f" {mark} 网络 {n.get('id')}  status={n.get('status')}  type={n.get('type')}  "
              f"assigned={','.join(n.get('assignedAddresses') or []) or '-'}")
        if n.get("id") == args.network:
            target = n

    if target is None:
        print(f"\n未加入网络 {args.network}：先加入（tools\\zerotier_join.bat 或 ZeroTier 桌面端 Join Network）")
        return 2
    if target.get("status") != "OK":
        print("\n已加入但未生效：")
        if not reachable:
            print("  · 本机连不上 ZeroTier 根节点 → 换网络（手机热点/能出国的网络）或加代理后再试")
        print(f"  · 若网络是 PRIVATE，需要在 https://my.zerotier.com 授权成员 {st.get('address')}")
        print(f"  · 当前 assigned={target.get('assignedAddresses') or []}（授权并连上后会拿到 172.22.x.x）")
        return 1
    print("\nZeroTier 正常，可以直接用 config/host.yaml 里的 ZeroTier 地址。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
