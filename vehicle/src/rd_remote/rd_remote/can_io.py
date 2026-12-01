"""CAN 收发抽象：socketcan 真实总线，或内置的仿真底盘。

为什么要有 sim 后端：
  1. 无 root / 无底盘时也能联调整条控制链路（Windows 客户端开发用）；
  2. 故障注入测试需要可控的底盘行为；
  3. 真实 CAN 一旦误发指令就是物理运动，测试应尽量留在 vcan/sim。

生产过程必须使用 socketcan + 真实 can0。
"""

from __future__ import annotations

import errno
import queue
import select
import socket
import struct
import threading
import time
from typing import Optional, Tuple

CAN_FRAME = struct.Struct("=IB3x8s")   # struct can_frame 16B
CAN_EFF_MASK = 0x1FFFFFFF


class CanInterface:
    def open(self) -> None: raise NotImplementedError
    def close(self) -> None: raise NotImplementedError
    def send(self, can_id: int, data: bytes) -> None: raise NotImplementedError
    def recv(self, timeout: float) -> Optional[Tuple[int, bytes]]: raise NotImplementedError


class SocketCan(CanInterface):
    def __init__(self, ifname: str = "can0") -> None:
        self.ifname = ifname
        self._sock: Optional[socket.socket] = None

    def open(self) -> None:
        s = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        s.bind((self.ifname,))
        s.setblocking(False)
        self._sock = s

    def close(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def send(self, can_id: int, data: bytes) -> None:
        if self._sock is None:
            raise RuntimeError("CAN 未打开")
        payload = bytes(data).ljust(8, b"\x00")[:8]
        self._sock.send(CAN_FRAME.pack(can_id, len(data), payload))

    def recv(self, timeout: float) -> Optional[Tuple[int, bytes]]:
        if self._sock is None:
            return None
        r, _, _ = select.select([self._sock], [], [], timeout)
        if not r:
            return None
        try:
            raw = self._sock.recv(CAN_FRAME.size)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return None
            raise
        if len(raw) < CAN_FRAME.size:
            return None
        can_id, dlc, data = CAN_FRAME.unpack(raw)
        return (can_id & CAN_EFF_MASK, data[:dlc])


class SimChassis(CanInterface):
    """最小底盘模型：一阶速度跟踪 + 转角直通 + 固定电量。

    只在 sim 模式使用；状态帧格式与 0x010 完全一致，便于上层代码零改动。
    """

    def __init__(self, accel: float = 1.0, battery: int = 87,
                 status_id: int = 0x010, flags: int = 0x00) -> None:
        self.accel = accel
        self.battery = battery
        self.status_id = status_id
        self.flags = flags
        self.speed = 0.0
        self.steer_deg = 0.0
        self.estop = False
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_cmd_time = 0.0
        self._rx: "queue.Queue[Tuple[int, bytes]]" = queue.Queue(maxsize=200)

    def open(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="sim-chassis", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.0)

    def send(self, can_id: int, data: bytes) -> None:
        if len(data) < 2:
            return
        with self._lock:
            self._last_cmd_time = time.monotonic()
            if data[0] == 0x01 and data[1] == 0x04:
                self.estop = data[2] >= 0xFF
                self.speed = 0.0
            elif data[0] == 0x01 and data[1] == 0x01 and len(data) >= 6:
                speed_mmps, steer_cdeg = struct.unpack_from("<hh", data, 2)
                self.speed = speed_mmps / 1000.0
                self.steer_deg = steer_cdeg / 100.0

    def recv(self, timeout: float) -> Optional[Tuple[int, bytes]]:
        try:
            return self._rx.get(timeout=max(0.001, timeout))
        except queue.Empty:
            return None

    def _run(self) -> None:
        dt = 0.02
        last = time.monotonic()
        while not self._stop.is_set():
            now = time.monotonic()
            dt = max(1e-3, now - last)
            last = now
            with self._lock:
                # 3 秒无指令视为失联，仿真底盘自行停车（真实底盘需厂商支持）
                if self._last_cmd_time and (now - self._last_cmd_time) > 3.0:
                    self.speed = 0.0
                cur = 0.0 if self.estop else self.speed
                data = struct.pack("<hh", int(cur * 1000), int(self.steer_deg * 100))
                frame = bytes([0x02, 0x02]) + data + bytes([self.battery, self.flags])
            try:
                self._rx.put_nowait((self.status_id, frame))
            except queue.Full:
                pass
            time.sleep(dt)


def open_interface(backend: str, ifname: str) -> CanInterface:
    if backend == "sim":
        return SimChassis()
    if backend == "socketcan":
        return SocketCan(ifname)
    raise ValueError("未知 CAN backend: %s" % backend)
