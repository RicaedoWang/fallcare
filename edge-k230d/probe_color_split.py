# -*- coding: utf-8 -*-
"""
双通道色彩分离实验：定位"推流画面发紫"到底出在哪一段。

背景（已实测）：
  chn1 RGBP888 的 np 数据 shape=(3,360,640) CHW，统计 R=85.5 G=102 B=81，色偏 13.9% —— 正常
  但推流 JPEG（chn0 RGB565 -> compress）统计 R=126 G=25 B=154 —— 严重发紫

本脚本做三件事：
  1. 解包 chn0 的 RGB565（高5位R/中6位G/低5位B），算统计；再算一次 R<->B 互换后的统计
  2. chn0 / chn1 各存一张 JPEG 到 /sdcard，拉回本地肉眼比对
  3. 打印两者的差异，直接判断是传感器出图问题还是 JPEG 编码问题
"""

import os
import gc
import time

import ulab.numpy as np
from media.sensor import *
from media.media import *

W, H = 640, 360
STEP = 16
_SENSOR = None


def stat565(a, swap=False):
    """解包 RGB565 (H,W) uint16 -> (r,g,b) 0~255。swap=True 时交换 R/B。"""
    sub = a[::STEP, ::STEP]
    r = (sub >> 11) & 0x1F
    g = (sub >> 5) & 0x3F
    b = sub & 0x1F
    rv = float(np.mean(r)) * 255.0 / 31.0
    gv = float(np.mean(g)) * 255.0 / 63.0
    bv = float(np.mean(b)) * 255.0 / 31.0
    return (bv, gv, rv) if swap else (rv, gv, bv)


def stat888(a):
    """CHW (3,H,W) -> (r,g,b)"""
    r = float(np.mean(a[0][::STEP, ::STEP]))
    g = float(np.mean(a[1][::STEP, ::STEP]))
    b = float(np.mean(a[2][::STEP, ::STEP]))
    return r, g, b


def show(tag, v):
    r, g, b = v
    s = (r + g + b) / 3.0 or 1.0
    dev = max(abs(r - s), abs(g - s), abs(b - s)) / s * 100
    print("[%-22s] R=%5.1f G=%5.1f B=%5.1f | 亮度=%5.1f | 色偏=%4.1f%%"
          % (tag, r, g, b, s, dev))


def save_jpg(img, path, q=80):
    try:
        data = img.compress(quality=q)
        with open(path, "wb") as f:
            f.write(data)
        print("[ok] 存 %s  %d 字节" % (path, len(data)))
        return True
    except Exception as e:
        print("[x] 存 %s 失败: %s" % (path, e))
        return False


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
    print("[ok] 双通道 640x360")

    for _ in range(35):
        sensor.snapshot(chn=CAM_CHN_ID_0)

    # ---------- chn0 RGB565 ----------
    i0 = sensor.snapshot(chn=CAM_CHN_ID_0)
    a0 = i0.to_numpy_ref()
    print("[chn0] shape=%s dtype=%s" % (a0.shape, a0.dtype))
    if len(a0.shape) == 2:
        show("chn0 565 原样", stat565(a0, False))
        show("chn0 565 R/B互换", stat565(a0, True))
    save_jpg(i0, "/sdcard/_c0.jpg", 80)

    # ---------- chn1 RGBP888 ----------
    i1 = sensor.snapshot(chn=CAM_CHN_ID_1)
    a1 = i1.to_numpy_ref()
    print("[chn1] shape=%s dtype=%s" % (a1.shape, a1.dtype))
    if len(a1.shape) == 3:
        show("chn1 888", stat888(a1))
    save_jpg(i1, "/sdcard/_c1.jpg", 80)

    # ---------- 同一帧再抓一次，排除 AE 抖动 ----------
    time.sleep(0.5)
    i0b = sensor.snapshot(chn=CAM_CHN_ID_0)
    a0b = i0b.to_numpy_ref()
    if len(a0b.shape) == 2:
        show("chn0 第二次", stat565(a0b, False))
    i1b = sensor.snapshot(chn=CAM_CHN_ID_1)
    a1b = i1b.to_numpy_ref()
    if len(a1b.shape) == 3:
        show("chn1 第二次", stat888(a1b))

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
