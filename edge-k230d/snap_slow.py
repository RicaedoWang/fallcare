# -*- coding: utf-8 -*-
"""snap_slow.py —— 判别实验：卡死到底是"推理"的锅，还是"消费慢于生产"的锅。

已知对照
--------
| 脚本              | 每帧耗时   | 消费速率 | 结果                     |
|-------------------|-----------|---------|--------------------------|
| snap_c0.py        | ~11.6 ms  | ~86 fps | 60 帧全通，零卡死         |
| falldown_fps.py   | ~44 ms    | ~23 fps | 20~30 帧之间停住（两次）  |

两个变量同时变了：一是加了推理，二是消费速率从 86 掉到 23。
本脚本把推理这一项彻底去掉，只用 sleep_ms 把节奏压到 25 fps 左右。
- 若仍卡死  -> 跟推理无关，是"消费慢于生产"导致 vbv2 缓冲池饿死/死锁
- 若全通    -> 那就是推理侧的问题（KPU/ai2d），回来继续查

顺带做两件事
------------
1. 打印 Sensor 上跟帧率有关的方法名，为下一步"限制传感器帧率"探路
2. 每 10 帧打印一次进度和内存，卡在哪一帧一眼可见
"""

import os
import sys
import gc
import time

SLOW_FRAMES = 80
SLOW_MS = 40           # 40 ms/帧 ≈ 25 fps，与"取帧+推理"的实际节奏接近

RGB_SIZE = [640, 360]


def say(msg):
    print("[slow] " + msg)


def main():
    for p in ("/sdcard", "/sdcard/examples", "/sdcard/examples/05-AI-Demo"):
        if p not in sys.path:
            sys.path.append(p)

    try:
        os.exitpoint(os.EXITPOINT_ENABLE)
    except Exception:
        pass

    from media.sensor import Sensor, CAM_CHN_ID_0, PIXEL_FORMAT_RGB_888_PLANAR
    from media.media import MediaManager

    # --- 探路：Sensor 上有哪些可能控帧率的接口 ---
    names = [n for n in dir(Sensor) if ("rate" in n.lower() or "fps" in n.lower()
                                        or "frame" in n.lower())]
    say("Sensor rate-ish API: " + str(names))

    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    sensor.set_framesize(width=RGB_SIZE[0], height=RGB_SIZE[1], chn=CAM_CHN_ID_0)
    sensor.set_pixformat(PIXEL_FORMAT_RGB_888_PLANAR, chn=CAM_CHN_ID_0)
    MediaManager.init()
    sensor.run()
    say("sensor ok")

    gc.collect()
    mem0 = gc.mem_free()
    say("mem before=%d" % mem0)

    times = []
    t_begin = time.ticks_ms()

    for i in range(SLOW_FRAMES):
        try:
            os.exitpoint()
        except Exception:
            pass
        t0 = time.ticks_ms()
        im = sensor.snapshot(chn=CAM_CHN_ID_0)
        t1 = time.ticks_ms()
        times.append(t1 - t0)
        time.sleep_ms(SLOW_MS)
        if (i + 1) % 10 == 0:
            say("  %d/%d snap=%d mem=%d"
                % (i + 1, SLOW_FRAMES, t1 - t0, gc.mem_free()))

    t_end = time.ticks_ms()
    span = t_end - t_begin
    say("===RESULT===")
    say("frames=%d span_ms=%d" % (SLOW_FRAMES, span))
    say("consume_fps=%.2f" % (SLOW_FRAMES * 1000.0 / span if span else 0))
    say("snap avg=%.1f min=%d max=%d" % (sum(times) / len(times), min(times), max(times)))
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
