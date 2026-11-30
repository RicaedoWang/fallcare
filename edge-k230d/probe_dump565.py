# -*- coding: utf-8 -*-
"""
把 chn0(RGB565) 与 chn1(RGBP888) 的抽样原始字节 dump 出来，PC 端算颜色。

为什么这么绕：ulab 这版不支持 ndarray 的 >> / astype，位运算解 565 直接抛
TypeError。与其在板子上跟它搏斗，不如按步长抽样把字节拉回 PC，
本地 numpy 想怎么解就怎么解，还能顺便验证字节序。

抽样 a[::8, ::8] = 45x80 像素，565 两字节 → 7200 字节，base64 约 9.6 KB，串口几秒就完。
"""

import ubinascii

import ulab.numpy as np
from media.sensor import *
from media.media import *

W, H = 640, 360
S = 8
_SENSOR = None


def main():
    global _SENSOR
    sensor = Sensor(width=1280, height=960)
    _SENSOR = sensor
    sensor.reset()
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
    sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_1)
    sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_1)
    try:
        MediaManager.init()
    except Exception as e:
        print("[info] MediaManager.init: %s" % e)
    sensor.run()

    for _ in range(35):
        sensor.snapshot(chn=CAM_CHN_ID_0)

    i0 = sensor.snapshot(chn=CAM_CHN_ID_0)
    a0 = i0.to_numpy_ref()
    # ulab 的 tobytes 只认 dense 数组，步长切片是 view，所以手工抽样
    b0 = bytearray()
    for y in range(0, H, S):
        for x in range(0, W, S):
            b0.append(a0[y, x, 0])
            b0.append(a0[y, x, 1])

    # 关键：同一帧再取 chn1，避免 AE 抖动导致两边不是同一画面
    i1 = sensor.snapshot(chn=CAM_CHN_ID_1)
    a1 = i1.to_numpy_ref()
    b1 = bytearray()
    for c in range(a1.shape[0]):
        for y in range(0, H, S):
            for x in range(0, W, S):
                b1.append(a1[c, y, x])

    print("CHN0SHAPE %s" % (a0.shape,))
    print("CHN1SHAPE %s" % (a1.shape,))

    print("DUMP0 %d" % len(b0))
    print(ubinascii.b2a_base64(b0).decode())
    print("END0")
    print("DUMP1 %d" % len(b1))
    print(ubinascii.b2a_base64(b1).decode())
    print("END1")
    print("[done]")


try:
    main()
except KeyboardInterrupt:
    print("[stop] Ctrl-C")
except Exception as e:
    print("[fatal] %s: %s" % (type(e).__name__, e))
finally:
    try:
        if _SENSOR:
            _SENSOR.stop()
    except Exception:
        pass
    try:
        MediaManager.deinit()
    except Exception:
        pass
    print("[cleanup]")
