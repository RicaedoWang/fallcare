# -*- coding: utf-8 -*-
"""snap_only.py —— 隔离实验 A：只取帧，不推理。

目的
----
`falldown_fps.py` 在第 10 帧之后卡死（第 11~20 帧之间，60 秒零输出）。
单帧 44 ms 所以 60 帧只要 2.6 秒，这必然是资源耗尽，不是"慢"。

两种可能必须分开：
  a) 取帧侧：sensor 的 VB 缓冲池被耗光（日志 `vb common pool count 2` / `buffer_num 4`）
  b) 推理侧：KPU 输出 tensor 在 C 池里累积不还

本脚本只做 (a)：开 sensor、连续 snapshot 60 次、每 10 次报一行。
不加载任何 kmodel，不碰 nncase_runtime。

- 若本脚本也卡在第 10~20 帧 → 取帧侧的问题，跟模型无关
- 若本脚本顺利跑完 60 帧 → 取帧没问题，锅在推理侧
"""

import os
import sys
import gc
import time

FRAMES = 60
RGB_SIZE = [640, 360]


def say(msg):
    print("[snap] " + msg)


def main():
    for p in ("/sdcard", "/sdcard/examples"):
        if p not in sys.path:
            sys.path.append(p)

    try:
        os.exitpoint(os.EXITPOINT_ENABLE)
    except Exception:
        pass

    from media.sensor import Sensor, CAM_CHN_ID_2, PIXEL_FORMAT_RGB_888_PLANAR
    from media.media import MediaManager

    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    sensor.set_framesize(width=RGB_SIZE[0], height=RGB_SIZE[1], chn=CAM_CHN_ID_2)
    sensor.set_pixformat(PIXEL_FORMAT_RGB_888_PLANAR, chn=CAM_CHN_ID_2)
    MediaManager.init()
    sensor.run()
    say("sensor ok")

    gc.collect()
    mem0 = gc.mem_free()
    say("mem=%d" % mem0)

    t_begin = time.ticks_ms()
    for i in range(FRAMES):
        t0 = time.ticks_ms()
        im = sensor.snapshot(chn=CAM_CHN_ID_2)
        t1 = time.ticks_ms()
        # 碰一下数组，确认拿到的不是空壳
        n = im.to_numpy_ref().shape
        if (i + 1) % 5 == 0:
            say("  %d/%d snap=%dms shape=%s" % (i + 1, FRAMES, t1 - t0, str(n)))

    t_end = time.ticks_ms()
    say("all %d frames ok, span=%d ms" % (FRAMES, t_end - t_begin))
    gc.collect()
    say("mem after=%d (delta=%d)" % (gc.mem_free(), gc.mem_free() - mem0))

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
