#!/bin/bash
# 停止四路视频
pkill -x rd_video 2>/dev/null
sleep 1
echo 'stopped rd_video'
