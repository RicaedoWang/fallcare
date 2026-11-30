# -*- coding: utf-8 -*-
"""
chn0 RGB565 真实颜色定位（v2：ulab 没有 astype，改用纯 uint8 位运算）

chn0 的 to_numpy_ref() 是 (H, W, 2) uint8 —— 一个像素两字节。
解 565 只需要：
  R5 = 高字节 >> 3
  G6 = ((高字节 & 0x07) << 3) | (低字节 >> 5)
  B5 = 低字节 & 0x1F
但"哪一字节是高字节"未知，所以两种顺序都试，每种再试 R/B 互换，共 4 种。
拿 chn1 RGBP888（已验证正常）当基准对齐。
"""

import os

import ulab.numpy as np
from media.sensor import *
from media.media import *

W, H = 640, 360
STEP = 8
_SENSOR = None


def stat565(a, hi_first, swap):
    h = a[:, :, 0]
    l = a[:, :, 1]
    hb = h if hi_first else l
    lb = l if hi_first else h
    hb = hb[::STEP, ::STEP]
    lb = lb[::STEP, ::STEP]
    r5 = (hb >> 3) & 0x1F
    g6 = ((hb & 0x07) << 3) | (lb >> 5)
    b5 = lb & 0x1F
    r = float(np.mean(r5)) * 255.0 / 31.0
    g = float(np.mean(g6)) * 255.0 / 63.0
    b = float(np.mean(b5)) * 255.0 / 31.0
    return (b, g, r) if swap else (r, g, b)


def stat888(a):
    return (float(np.mean(a[0][::STEP, ::STEP])),
            float(np.mean(a[1][::STEP, ::STEP])),
            float(np.mean(a[2][::STEP, ::STEP])))


def show(tag, v):
    r, g, b = v
    s = (r + g + b) / 3.0 or 1.0
    dev = max(abs(r - s), abs(g - s), abs(b - s)) / s * 100
    print("[%-24s] R=%5.1f G=%5.1f B=%5.1f | 亮度=%5.1f | 色偏=%4.1f%%"
          % (tag, r, g, b, s, dev))


def scan_venc_examples():
    for root in ("/sdcard/examples", "/sdcard"):
        try:
            for dirpath, dirs, files in os.walk(root):
                if dirpath.count("/") > 5:
                    dirs[:] = []
                    continue
                for fn in files:
                    if "venc" in fn.lower() or "h264" in fn.lower() or "jpeg" in fn.lower():
                        print("[find] %s/%s" % (dirpath, fn))
        except Exception as e:
            print("[scan] %s: %s" % (root, e))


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
    print("[chn0] shape=%s" % (a0.shape,))
    if len(a0.shape) == 3:
        show("565 高前 原样", stat565(a0, True, False))
        show("565 高前 R/B换", stat565(a0, True, True))
        show("565 低前 原样", stat565(a0, False, False))
        show("565 低前 R/B换", stat565(a0, False, True))

    i1 = sensor.snapshot(chn=CAM_CHN_ID_1)
    show("chn1 888 基准", stat888(i1.to_numpy_ref()))

    scan_venc_examples()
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
