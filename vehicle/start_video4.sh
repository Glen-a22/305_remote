#!/bin/bash
# 四路 GMSL 视频（前/后/左/右）一键启动，手动选择画质档。
#
#   ./start_video4.sh normal   # 正常档：前 2.2M / 后 1.2M / 左右 0.8M，总约 5.0Mbps
#   ./start_video4.sh weak     # 弱网档：前 1.2M / 后 0.6M / 左右 0.25M，总约 2.3Mbps
#
# 端口映射按 video0_1_2_3 接口：0=右 1=前 2=后 3=左
# 浏览器端：8443 前视 / 8444 后视 / 8445 左视 / 8446 右视
#
# 注意：这颗 IMX390 的 V4L2 只支持 30fps，设 20/15/12fps 会 not-negotiated；
# 所以两档都按 30fps 采集+编码，弱网档靠“降分辨率 + 降码率”省流量，不自动切换。
export LANG=C

PROFILE="${1:-normal}"
case "$PROFILE" in
  normal)
    FRONT_BIT=2200000; FRONT_W=1280; FRONT_H=720
    REAR_BIT=1200000;  REAR_W=960;   REAR_H=540
    SIDE_BIT=800000;   SIDE_W=960;   SIDE_H=540
    ;;
  weak)
    FRONT_BIT=1200000; FRONT_W=1280; FRONT_H=720
    REAR_BIT=600000;   REAR_W=960;   REAR_H=540
    SIDE_BIT=250000;   SIDE_W=640;   SIDE_H=360
    ;;
  *)
    echo "用法: $0 [normal|weak]" >&2
    exit 2
    ;;
esac

pkill -x rd_video 2>/dev/null
sleep 1

source /opt/ros/humble/setup.bash
source /home/nvidia/gk/remote/install/setup.bash

start_one() {
  local name=$1 dev=$2 port=$3 bitrate=$4 ow=$5 oh=$6
  setsid ros2 run rd_remote rd_video --ros-args \
    -r __node:=rd_video_$name \
    -p device:=/dev/video$dev \
    -p ws_host:=0.0.0.0 \
    -p ws_port:=$port \
    -p bitrate:=$bitrate \
    -p width:=1920 -p height:=1080 -p fps:=30 \
    -p out_width:=$ow -p out_height:=$oh \
    >/tmp/rdvideo_$name.log 2>&1 < /dev/null &
  echo "$name pid=$!"
}

echo "profile=$PROFILE"
start_one front 1 8443 "$FRONT_BIT" "$FRONT_W" "$FRONT_H"
start_one rear  2 8444 "$REAR_BIT"  "$REAR_W"  "$REAR_H"
start_one left  3 8445 "$SIDE_BIT"  "$SIDE_W"  "$SIDE_H"
start_one right 0 8446 "$SIDE_BIT"  "$SIDE_W"  "$SIDE_H"

sleep 5
echo '--- ports ---'
ss -ltn 2>/dev/null | grep -E '844[3-6]' || true
