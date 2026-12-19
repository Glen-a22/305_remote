#!/bin/bash
# 停止雷达可视化链路（只停 rd_lidar，雷达驱动保持运行）
export LANG=C
pkill -x rd_lidar 2>/dev/null && echo 'rd_lidar stopped' || echo 'rd_lidar not running'
