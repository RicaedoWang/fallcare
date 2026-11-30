# -*- coding: utf-8 -*-
# =============================================================================
# probe_mem.py —— 量 chn1 分辨率到底吃掉多少堆，以及缓冲数能不能降
#
# 背景：640x360 才喂得动 falldown（实测 Fall 0.5+），但三模型+屏一起上会死。
# 死因是 C 层 buffer 分配失败——它不抛异常，就是死等，所以必须先算清账再改。
#
# 这个探针只开相机、不加载模型，逐级打印 gc.mem_free()，把每一笔开销分开。
# =============================================================================
import gc
import os
import time

from media.sensor import *
from media.media import *

W, H = 640, 360
FRAMES = 6


def mem(tag):
    gc.collect()
    print("[mem] %-28s %5d KB" % (tag, gc.mem_free() // 1024))


def main():
    mem("起点（未开相机）")

    # 相机对象会不会支持设缓冲数？先看签名，别瞎调
    names = [n for n in dir(Sensor) if "buffer" in n.lower() or "buf" in n.lower()]
    print("[api] Sensor 里跟 buffer 有关的：", names)

    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    mem("sensor 构造+reset")

    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
    sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_1)
    sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_1)
    mem("配置完成（未 init/run）")

    MediaManager.init()
    mem("MediaManager.init")

    sensor.run()
    mem("sensor.run（缓冲已分配）")

    for _ in range(8):
        sensor.snapshot(chn=CAM_CHN_ID_0)
        sensor.snapshot(chn=CAM_CHN_ID_1)
    mem("各拍 8 帧（预热后）")

    t0 = time.ticks_ms()
    for _ in range(FRAMES):
        sensor.snapshot(chn=CAM_CHN_ID_0)
        sensor.snapshot(chn=CAM_CHN_ID_1)
    dt = time.ticks_ms() - t0
    print("[dual] 双通道取帧 %d 帧 %.0f ms -> %.1f fps"
          % (FRAMES, dt, FRAMES * 1000.0 / dt if dt else 0))

    mem("收工前")
    sensor.stop()
    mem("sensor.stop 之后")
    MediaManager.deinit()
    mem("MediaManager.deinit 之后")
    print("[done]")


try:
    main()
except Exception as e:
    print("[FATAL] %s: %s" % (type(e).__name__, e))
