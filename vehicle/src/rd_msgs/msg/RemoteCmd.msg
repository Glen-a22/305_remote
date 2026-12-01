# 操作端经 UDP 下发、由 rd_ctrl_gw 校验后发布的原始指令（未限幅）
std_msgs/Header header

uint32 seq          # 发送端单调序号
uint32 t_send_ms    # 操作端单调时钟(ms)
uint32 recv_ms      # 车端收到时的单调时钟(ms)，由 ctrl_gw 填
int16  steer_cdeg   # 目标前轮转角，0.01deg，左正右负
int16  speed_mmps   # 目标速度，mm/s，前正后负
uint16 flags        # bit0 deadman, bit1 estop_req, bit2 brake, bit3 reverse,
                    # bit4 lights, bit5 arm_req, bit6 disarm_req, bit7 takeover
uint8  mode         # 0 IDLE, 1 REMOTE, 2 AUTO
uint32 session_id
