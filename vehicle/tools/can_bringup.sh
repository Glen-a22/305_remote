#!/bin/bash
# 启用 can0（Jetson Orin，500 kbps）。需要 root。
# 用法: sudo bash tools/can_bringup.sh [can0]
set -e
IF=${1:-can0}
echo "[1/4] pinmux"
busybox devmem 0x0c303018 w 0xc458 2>/dev/null || true
busybox devmem 0x0c303010 w 0xc400 2>/dev/null || true
busybox devmem 0x0c303008 w 0xc458 2>/dev/null || true
busybox devmem 0x0c303000 w 0xc400 2>/dev/null || true
echo "[2/4] modprobe"
modprobe can; modprobe can_raw; modprobe mttcan
echo "[3/4] link $IF 500kbps"
ip link set down "$IF" 2>/dev/null || true
ip link set "$IF" type can bitrate 500000
ip link set up "$IF"
echo "[4/4] 状态"
ip -details link show "$IF" | head -3
echo "OK: $IF up"
