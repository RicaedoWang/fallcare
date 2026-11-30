# -*- coding: utf-8 -*-
"""snap_c0.py —— 隔离实验 B：换回 CHN_ID_0 取 RGB888P，验证是不是通道的锅。

已知对照
--------
| 脚本 | 通道 | 格式 | 结果 |
|---|---|---|---|
| `cam_stream.py` | CHN_ID_0 | RGB565 | 连续 70 秒 / 357 帧 / 零卡死 |
| `falldown_fps.py` | CHN_ID_2 | RGB888P | 第 11~20 帧之间卡死 |
| `snap_only.py` | CHN_ID_2 | RGB888P | 未跑起来（板子已卡） |

官方 `PipeLine.create()` 配的是**双通道**：CHN_ID_0（YUV420 喂显示）+ CHN_ID_2（RGB888P 喂 AI）。
我只配了 CHN_ID_2，没有显示通道消费 CHN_ID_0，`vb common pool count 2` 的缓冲池
可能被 CHN_ID_0 的单向写入占满，十几帧后 CHN_ID_2 就再也等不到可用缓冲。

本脚本换成 **CHN_ID_0 + RGB888P**：
- 若 60 帧跑完 → 问题在 CHN_ID_2，改用 CHN_ID_0 即可
- 若同样卡在十几帧 → 问题在 RGB888P 格式本身，需回退到 RGB565 再手工转换

每 5 帧打一行，卡住时能定位到具体帧号。
"""

import os
import sys
import gc
import time

FRAMES = 60
RGB_SIZE = [640, 360]


def say(msg):
    print("[c0] " + msg)


def main():
    for p in ("/sdcard", "/sdcard/examples"):
        if p not in sys.path:
            sys.path.append(p)

    try:
        os.exitpoint(os.EXITPOINT_ENABLE)
    except Exception:
        pass

    from media.sensor import Sensor, CAM_CHN_ID_0, PIXEL_FORMAT_RGB_888_PLANAR
    from media.media import MediaManager

    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    sensor.set_framesize(width=RGB_SIZE[0], height=RGB_SIZE[1], chn=CAM_CHN_ID_0)
    sensor.set_pixformat(PIXEL_FORMAT_RGB_888_PLANAR, chn=CAM_CHN_ID_0)
    MediaManager.init()
    sensor.run()
    say("sensor ok chn0 rgb888p")

    gc.collect()
    say("mem=%d" % gc.mem_free())

    t_begin = time.ticks_ms()
    for i in range(FRAMES):
        t0 = time.ticks_ms()
        im = sensor.snapshot(chn=CAM_CHN_ID_0)
        t1 = time.ticks_ms()
        shape = im.to_numpy_ref().shape
        if (i + 1) % 5 == 0:
            say("  %d/%d snap=%dms shape=%s" % (i + 1, FRAMES, t1 - t0, str(shape)))

    t_end = time.ticks_ms()
    say("ALL %d ok span=%d ms avg=%.1f ms"
        % (FRAMES, t_end - t_begin, (t_end - t_begin) * 1.0 / FRAMES))
    gc.collect()
    say("mem after=%d" % gc.mem_free())

    try:
        sensor.stop()
        MediaManager.deinit()
    except Exception as e:
        say("stop fail %s" % e)

    say("DONE")


try:
    main()
except Exception as exc:
    print("!! FATAL %s: %s" % (type(exc).__name__, exc))
