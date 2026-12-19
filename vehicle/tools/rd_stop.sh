#!/bin/bash
# 停止所有远程驾驶相关进程（含 ros2 launch）。
# 关键点：必须排除"当前进程及其祖先链"，否则会把调用它的 shell 一起杀掉
# （因为调用者命令行里往往就含 rd_remote）。

EXACT="rd_can rd_safety rd_ctrl_gw rd_telemetry rd_video rd_lidar"
PAT="ros2 launch rd_remote|rd_cli_client|rd_flow_test"

skip=""
p=$$
while [ -n "$p" ] && [ "$p" != "1" ]; do
  skip="$skip $p"
  p=$(ps -o ppid= -p "$p" 2>/dev/null | tr -d ' ')
done

is_ancestor() {
  case " $skip " in *" $1 "*) return 0;; esac
  return 1
}

# 1) 精确进程名（ROS 节点脚本名）
for name in $EXACT; do
  pkill -x "$name" 2>/dev/null
done

# 2) 命令行匹配（launch / 调试客户端）
for p in $(pgrep -f "$PAT" 2>/dev/null); do
  is_ancestor "$p" && continue
  kill -TERM "$p" 2>/dev/null
done

sleep 1
for name in $EXACT; do
  pkill -9 -x "$name" 2>/dev/null
done
for p in $(pgrep -f "$PAT" 2>/dev/null); do
  is_ancestor "$p" && continue
  kill -9 "$p" 2>/dev/null
done

echo "已停止远程驾驶进程；端口占用："
ss -lunp 2>/dev/null | grep -E ":7000|:7001" || echo "  7000/7001 空闲"
