#!/bin/bash
# 启动雷达可视化链路：RoboSense 驱动（若未运行）+ rd_lidar 节点（WS 8447）
#
# 用法：
#   ./start_lidar.sh
#   ./start_lidar.sh stop      # 只停 rd_lidar（雷达驱动不动）
#
# 分工：
#   rslidar_sdk_node（auto_driving 包）发布 /rslidar_points
#   rd_lidar（gk/remote 的 rd_remote 包）订阅并转成 WS 8447 俯视点云
# 本脚本会 source auto_driving 的 install，并在驱动没跑时启动它；
# 雷达接 eth1；本车驱动端口配置 55555（rslidar_sdk/config/config.yaml）。
export LANG=C

if [ "$1" = "stop" ]; then
  pkill -x rd_lidar 2>/dev/null && echo 'rd_lidar stopped' || echo 'rd_lidar not running'
  exit 0
fi

source /opt/ros/humble/setup.bash
source /home/nvidia/auto_driving/install/setup.bash 2>/dev/null
source /home/nvidia/gk/remote/install/setup.bash 2>/dev/null

pkill -x rd_lidar 2>/dev/null
sleep 1

CARRIER=0
for i in eth1 enP1p1s0 enx26cd7277ff99; do
  if [ "$(cat /sys/class/net/$i/carrier 2>/dev/null)" = "1" ]; then
    CARRIER=1
    echo "ethernet link: $i"
  fi
done
if [ "$CARRIER" = "0" ]; then
  echo "WARN: 没有以太网 LINK（eth1/enP1p1s0），雷达可能没接线或没上电"
  echo "      驱动端口配置：$(grep -E 'msop_port|difop_port' \
    /home/nvidia/auto_driving/src/driver/lidar/lidar_sdk_humble/src/rslidar_sdk/config/config.yaml 2>/dev/null | tr -s ' ' | paste -sd ',')"
fi

if ! pgrep -f rslidar_sdk_node >/dev/null; then
  echo 'starting rslidar_sdk_node ...'
  setsid ros2 run rslidar_sdk rslidar_sdk_node \
    >/tmp/rslidar_driver.log 2>&1 < /dev/null &
  sleep 3
else
  echo 'rslidar_sdk_node already running'
fi

LIDAR_PARAMS=/home/nvidia/gk/remote/install/rd_remote/share/rd_remote/config/rd_params.yaml

# 加载 rd_params.yaml 的 rd_lidar_node 段（use_tf、回退外参、过滤参数都从这里来）。
setsid ros2 run rd_remote rd_lidar --ros-args \
  --params-file "$LIDAR_PARAMS" \
  -r __node:=rd_lidar_node \
  -p ws_host:=0.0.0.0 \
  -p ws_port:=8447 \
  >/tmp/rdlidar.log 2>&1 < /dev/null &
echo "rd_lidar pid=$!"

sleep 3
echo '--- port 8447 ---'
ss -ltn 2>/dev/null | grep 8447 || echo '8447 not listening'
echo '--- rd_lidar log ---'
tail -8 /tmp/rdlidar.log
echo '--- lidar hz (5s) ---'
timeout 5 ros2 topic hz /rslidar_points 2>&1 | tail -3
