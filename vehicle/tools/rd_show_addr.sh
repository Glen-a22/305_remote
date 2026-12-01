#!/bin/bash
# 显示车端可用于客户端连接的地址（优先稳定 IPv6，其次 ZeroTier，最后局域网 IPv4）
# 用法: bash tools/rd_show_addr.sh

echo "================ 远程驾驶车端连接信息 ================"

# 1) 稳定 IPv6（排除 temporary 隐私地址：它每几小时轮换）
V6=$(ip -6 addr show dev wlP7p1s0 scope global 2>/dev/null \
     | grep -v temporary | grep inet6 | awk '{print $2}' | cut -d/ -f1 | head -1)
if [ -n "$V6" ]; then
  echo "公网 IPv6（稳定）: $V6"
  echo "  控制/遥测: udp  [$V6]:7000  /  [$V6]:7001"
  echo "  视频    : ws   ws://[$V6]:8443"
else
  echo "公网 IPv6: 无"
fi

# 2) ZeroTier
for zt in $(ip -brief addr 2>/dev/null | awk '$1 ~ /^zt/ {print $1}'); do
  A=$(ip -brief addr show "$zt" 2>/dev/null | awk '{print $3}' | cut -d/ -f1 | head -1)
  [ -n "$A" ] && echo "ZeroTier ($zt): $A   → 客户端连 $A"
done

# 3) 局域网 IPv4
for ifc in wlP7p1s0 eth1; do
  A=$(ip -4 -brief addr show "$ifc" 2>/dev/null | awk '{print $3}' | cut -d/ -f1 | head -1)
  case "$A" in
    172.27.*|172.20.*|192.168.4[23].*) : ;;   # 常见手机热点网段，与局域网区分
    *) [ -n "$A" ] && echo "局域网 IPv4 ($ifc): $A" ;;
  esac
done

echo "-----------------------------------------------------"
echo "客户端本机 IPv6 可用下面命令查（Windows PowerShell）:"
echo "  ipconfig | findstr /i \"IPv6\""
echo "注意：客户端入站需放行 UDP 7001 与 ICMPv6，否则收不到遥测。"
echo "====================================================="
