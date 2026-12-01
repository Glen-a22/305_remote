# 底盘 CAN 0x010 回读状态
std_msgs/Header header

float32 speed_mps
float32 steer_rad
uint8   battery
uint8   flags       # 原始 flags 字节
bool    estop       # 按 estop_polarity 解码后的急停状态
uint32  can_id      # 实际收到状态的 CAN ID
uint16  age_ms      # 距本帧的耗时
