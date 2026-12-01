#!/usr/bin/env python3
"""rd_cam_bench.py —— GMSL 相机实际出帧率实测。

解决的问题：v4l2-ctl / 相机工具显示的 "30 fps" 是**协商参数**，不是实际出帧率。
多路并发掉帧时，必须实测"单位时间内真正拿到多少帧"。

用法：
  # 单路逐个测（基线）
  python3 tools/rd_cam_bench.py --devices 0,2,4,6 --seconds 5 --mode raw

  # 四路并发，不编码（测 CSI/VI 带宽与相机本身）
  python3 tools/rd_cam_bench.py --devices 0,2,4,6 --seconds 5 --mode raw --parallel

  # 四路并发，带硬编码（测 NVENC 是否成为瓶颈）
  python3 tools/rd_cam_bench.py --devices 0,2,4,6 --seconds 5 --mode encode --parallel

  # 只测某两路
  python3 tools/rd_cam_bench.py --devices 4,6 --seconds 5 --parallel
"""

from __future__ import annotations

import argparse
import threading
import time

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

Gst.init(None)


class Bench:
    def __init__(self, index: int, device: str, width: int, height: int,
                 fps: int, mode: str, pixel_format: str) -> None:
        self.index = index
        self.device = device
        self.width = width
        self.height = height
        self.fps = fps
        self.mode = mode
        self.fmt = pixel_format
        self.frames = 0
        self.first_frame_at = 0.0
        self.last_frame_at = 0.0
        self.pipeline = None
        self.error = ""

    def build(self) -> str:
        src = ("v4l2src device=%s io-mode=2 do-timestamp=true ! "
               "video/x-raw,format=%s,width=%d,height=%d,framerate=%d/1"
               % (self.device, self.fmt, self.width, self.height, self.fps))
        if self.mode == "encode":
            chain = (src + " ! nvvidconv ! video/x-raw(memory:NVMM),format=NV12 ! "
                     "nvv4l2h264enc bitrate=3500000 control-rate=1 maxperf-enable=1 ! h264parse")
        else:
            chain = src
        return chain + " ! appsink name=sink emit-signals=true sync=false max-buffers=2 drop=true"

    def run(self) -> None:
        desc = self.build()
        try:
            self.pipeline = Gst.parse_launch(desc)
        except Exception as exc:  # noqa: BLE001
            self.error = "parse: %s" % exc
            return

        sink = self.pipeline.get_by_name("sink")
        sink.connect("new-sample", self._on_sample)
        bus = self.pipeline.get_bus()
        self.pipeline.set_state(Gst.State.PLAYING)

        end = time.monotonic() + self.seconds
        while time.monotonic() < end:
            msg = bus.timed_pop_filtered(100 * Gst.MSECOND, Gst.MessageType.ERROR)
            if msg is not None:
                err, dbg = msg.parse_error()
                self.error = "%s (%s)" % (err.message, dbg)
                break
        self.pipeline.set_state(Gst.State.NULL)

    def _on_sample(self, sink) -> int:
        sample = sink.emit("pull-sample")
        if sample is None:
            return 0
        now = time.monotonic()
        if self.frames == 0:
            self.first_frame_at = now
        self.last_frame_at = now
        self.frames += 1
        return 0

    def report(self) -> str:
        if self.error:
            return "video%-2d  错误: %s" % (self.index, self.error)
        # 用墙上时间算 fps：低帧率时用"帧间隔"会算出 3000fps 之类的假值
        fps = self.frames / self.seconds if self.seconds > 0 else 0.0
        return "video%-2d  %4d 帧 / %.1fs  →  %5.1f fps" % (
            self.index, self.frames, self.seconds, fps)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--devices", default="0,2,4,6")
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--mode", choices=["raw", "encode"], default="raw")
    ap.add_argument("--format", default="UYVY")
    ap.add_argument("--parallel", action="store_true", help="同时跑全部；默认逐个跑")
    args = ap.parse_args()

    devices = [d.strip() for d in args.devices.split(",") if d.strip()]
    print("模式=%s 分辨率=%dx%d@%d 时长=%.0fs 并发=%s"
          % (args.mode, args.width, args.height, args.fps, args.seconds, args.parallel))

    benches = []
    for d in devices:
        b = Bench(int(d), "/dev/video%s" % d, args.width, args.height,
                  args.fps, args.mode, args.format)
        b.seconds = args.seconds
        benches.append(b)

    t0 = time.monotonic()
    if args.parallel:
        threads = [threading.Thread(target=b.run) for b in benches]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    else:
        for b in benches:
            b.run()
            print("  " + b.report())
        return 0

    print("总耗时 %.1fs" % (time.monotonic() - t0))
    for b in benches:
        print("  " + b.report())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
