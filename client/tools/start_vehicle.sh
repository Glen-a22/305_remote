#!/usr/bin/env bash
# 车端（Jetson）一键启动：给操作端联调用。
# 用法：
#   bash start_vehicle.sh                 # 真实底盘（can0）
#   bash start_vehicle.sh sim             # 台架仿真底盘（不碰 CAN）
#   bash start_vehicle.sh socketcan vcan0 # vcan 台架
#
# 只启动车端，不会让车动；接管需要操作端按住死守并发 ARM_REQ。
set -euo pipefail

REPO="${RD_REPO:-/home/nvidia/gk/remote}"
BACKEND="${1:-socketcan}"
IFACE="${2:-can0}"

if [ ! -d "$REPO" ]; then
  echo "找不到车端仓库: $REPO（用 RD_REPO=/path/to/remote 覆盖）" >&2
  exit 1
fi

cd "$REPO"
# shellcheck disable=SC1091
source /opt/ros/humble/setup.bash
if [ -f install/setup.bash ]; then
  # shellcheck disable=SC1091
  source install/setup.bash
else
  echo "尚未编译：先执行 colcon build --symlink-install" >&2
  exit 1
fi

if [ "$BACKEND" = "socketcan" ]; then
  echo "[1/3] 启用 CAN $IFACE ..."
  sudo bash tools/can_bringup.sh "$IFACE"
  ip -details link show "$IFACE" | head -3 || true
else
  echo "[1/3] 跳过 CAN（backend=$BACKEND）"
fi

echo "[2/3] 检查 7000/7001 是否已被占用 ..."
ss -lunp 2>/dev/null | grep -E ':7000|:7001' && {
  echo "端口已被占用：先停掉已有车端实例（bash tools/rd_stop.sh）" >&2
  exit 1
} || true

echo "[3/3] 启动 rd_remote（backend=$BACKEND ifname=$IFACE）..."
echo "保持本终端前台运行；操作端联通测试：preflight_lan.bat / start_lan.bat"
exec ros2 launch rd_remote rd.launch.py backend:="$BACKEND" ifname:="$IFACE"
