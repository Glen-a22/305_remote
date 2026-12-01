# 视频链路状态，供安全层做"失明即停"
std_msgs/Header header

uint8   fps
uint16  bitrate_kbps
uint16  age_ms       # 距最近一帧编码输出的时间
uint8   clients      # 已连接客户端数
bool    streaming
