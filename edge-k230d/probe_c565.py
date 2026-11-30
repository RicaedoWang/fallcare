# -*- coding: utf-8 -*-
"""
定位 chn0 RGB565 的真实颜色 + 探查硬件 JPEG 编码能力。

已知：
  chn1 RGBP888  np shape=(3,360,640) CHW     R=82 G=98 B=77   正常
  chn0 RGB565   np shape=(360,640,2) uint16   —— 之前解包方式错误，没拿到数
  推流 JPEG     R=126 G=25 B=154             严重发紫（软件 JPEG）
  COM5 刷 "[omv] software JPEG" —— 说明走的是软件编码，不是 VENC

本脚本：
  1. 用正确方式重组 chn0 的 uint16（两种字节序 × R/B 互换，共 4 种），跟 chn1 对齐
  2. 打印有哪些编码相关模块（vencoder / media.venc ...）
  3. 试 YUV420SP 通道能否直接 compress（若可以，改用它出图能同时修色+提速）
"""

import os
import gc

import ulab.numpy as np
from media.sensor import *
from media.media import *

W, H = 640, 360
STEP = 8
_SENSOR = None


def unpack565(a, order, swap):
    """
    a: (H, W, 2) uint16 视图。按两字节重组 16 位，再解 5/6/5。
    order: 'lo_hi' 低字节在前 / 'hi_lo' 高字节在前
    swap : True 时按 BGR565 解（R/B 互换）
    """
    b0 = a[:, :, 0].astype(np.uint16)
    b1 = a[:, :, 1].astype(np.uint16)
    if order == "lo_hi":
        v = b0 | (b1 << 8)
    else:
        v = b1 | (b0 << 8)
    v = v[::STEP, ::STEP]
    c0 = (v >> 11) & 0x1F          # 高 5 位
    c1 = (v >> 5) & 0x3F           # 中 6 位
    c2 = v & 0x1F                  # 低 5 位
    v0 = float(np.mean(c0)) * 255.0 / 31.0
    v1 = float(np.mean(c1)) * 255.0 / 63.0
    v2 = float(np.mean(c2)) * 255.0 / 31.0
    return (v2, v1, v0) if swap else (v0, v1, v2)


def stat888(a):
    return (float(np.mean(a[0][::STEP, ::STEP])),
            float(np.mean(a[1][::STEP, ::STEP])),
            float(np.mean(a[2][::STEP, ::STEP])))


def show(tag, v):
    r, g, b = v
    s = (r + g + b) / 3.0 or 1.0
    dev = max(abs(r - s), abs(g - s), abs(b - s)) / s * 100
    print("[%-26s] R=%5.1f G=%5.1f B=%5.1f | 亮度=%5.1f | 色偏=%4.1f%%"
          % (tag, r, g, b, s, dev))


def main():
    global _SENSOR

    # ---------- 先探模块能力 ----------
    for mod in ("media.vencoder", "media.venc", "media.jpeg"):
        try:
            m = __import__(mod, None, None, [""])
            print("[mod] %s 可用 -> %s" % (mod, [n for n in dir(m) if not n.startswith("_")][:12]))
        except Exception as e:
            print("[mod] %s 不可用: %s" % (mod, e))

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
    print("[chn0] shape=%s dtype=%s" % (a0.shape, a0.dtype))
    if len(a0.shape) == 3 and a0.shape[2] == 2:
        for order in ("lo_hi", "hi_lo"):
            show("chn0 565 %s 原样" % order, unpack565(a0, order, False))
            show("chn0 565 %s R/B互换" % order, unpack565(a0, order, True))

    i1 = sensor.snapshot(chn=CAM_CHN_ID_1)
    a1 = i1.to_numpy_ref()
    show("chn1 888（基准）", stat888(a1))

    # ---------- 试 compress 的实际产出 ----------
    try:
        d = i0.compress(quality=80)
        print("[chn0 jpg] %d 字节" % len(d))
    except Exception as e:
        print("[chn0 jpg] %s" % e)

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
