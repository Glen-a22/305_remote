# 安全层输出的最终控制量（已限幅、已仲裁），can_node 唯一消费
std_msgs/Header header

float32 speed_mps   # 目标速度 m/s
float32 steer_rad   # 目标前轮转角 rad，左正右负
uint8   brake       # 0=不刹车, 1..5=制动等级, 255=全制动
uint8   source      # 0 none, 1 remote, 2 auto, 3 fallback
bool    estop       # 锁存急停
