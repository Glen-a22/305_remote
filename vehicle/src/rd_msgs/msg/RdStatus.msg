# 安全层状态，遥测与 HUD 的数据源
std_msgs/Header header

uint8   state       # 0 IDLE 1 ARMED 2 REMOTE 3 STOPPING 4 FAULT 5 AUTO
uint16  fault_bits
float32 out_speed_mps
float32 out_steer_rad
uint16  ctrl_age_ms
uint16  can_age_ms
bool    estop
uint8   battery
uint8   mode
uint16  rx_ok
uint16  rx_drop_auth
uint16  rx_drop_seq
uint16  rx_drop_src
