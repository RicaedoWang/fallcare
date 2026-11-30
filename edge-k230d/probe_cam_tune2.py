# -*- coding: utf-8 -*-
"""
相机色彩诊断 v2 —— 修正 CHW 布局的统计错误，并测出真正可用的调节项。

上一版的教训：
  to_numpy_ref() 返回 shape=(3, H, W)，是 CHW，不是 HWC！
  按 a[::step, ::step] 切片切的是通道维，算出来的 R=G=B 是假的。
  正确取法是 a[0] / a[1] / a[2] 各自 (H, W)。

已知不可用（实测抛 "not support ... now"）：
  set_auto_whitebal / set_auto_exposure

本脚本验证可用项：set_saturation / set_brightness / set_contrast / set_auto_blc
"""

import os
import gc
import time

import ulab.numpy as np
from media.sensor import *
from media.media import *

W, H = 640, 360
STEP = 16
WARM = 25
MAX_FRAMES = 1200

_SENSOR = None


def rgb_of(a):
    """a 是 (3, H, W) CHW。返回 (r, g, b) 抽样均值。"""
    try:
        r = float(np.mean(a[0][::STEP, ::STEP]))
        g = float(np.mean(a[1][::STEP, ::STEP]))
        b = float(np.mean(a[2][::STEP, ::STEP]))
        return r, g, b
    except Exception as e:
        print("   [err] %s" % e)
        return None


def measure(sensor, tag, n=WARM, frames=8):
    for _ in range(n):
        sensor.snapshot(chn=CAM_CHN_ID_1)
    acc = [0.0, 0.0, 0.0]
    got = 0
    for _ in range(frames):
        img = sensor.snapshot(chn=CAM_CHN_ID_1)
        v = rgb_of(img.to_numpy_ref())
        if v:
            acc[0] += v[0]
            acc[1] += v[1]
            acc[2] += v[2]
            got += 1
    if not got:
        print("[%s] 统计失败" % tag)
        return None
    r, g, b = acc[0] / got, acc[1] / got, acc[2] / got
    s = (r + g + b) or 1.0
    # 色偏指数：各通道相对均值的偏离，0 表示纯灰
    dev = max(abs(r - s / 3), abs(g - s / 3), abs(b - s / 3)) / (s / 3) * 100
    print("[%-18s] R=%5.1f G=%5.1f B=%5.1f | 亮度=%5.1f | 色偏=%4.1f%%"
          % (tag, r, g, b, s / 3, dev))
    return (r, g, b)


def try_call(fn, *args):
    try:
        fn(*args)
        return True
    except Exception as e:
        print("   [x] %s%s -> %s" % (fn.__name__, args, e))
        return False


def main():
    global _SENSOR
    sensor = Sensor(width=1280, height=960)
    _SENSOR = sensor
    sensor.reset()
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_1)
    sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_1)
    try:
        MediaManager.init()
    except Exception as e:
        print("[info] MediaManager.init: %s" % e)
    sensor.run()
    print("[ok] 相机 chn1 %dx%d RGBP888" % (W, H))

    img = sensor.snapshot(chn=CAM_CHN_ID_1)
    print("[shape] %s" % (img.to_numpy_ref().shape,))
    try:
        print("[exp] 曝光 %.0f us" % sensor.get_exposure_us())
    except Exception as e:
        print("[exp] %s" % e)

    # ---------- 基线 ----------
    base = measure(sensor, "A 默认", n=30)

    # ---------- 曝光：自动曝光是否在工作 ----------
    try:
        e1 = sensor.get_exposure_us()
        time.sleep(0.3)
        e2 = sensor.get_exposure_us()
        print("[auto-exp] 两次读数 %.0f / %.0f us（变了说明 AE 在工作）" % (e1, e2))
    except Exception as e:
        print("[auto-exp] %s" % e)

    # ---------- 饱和度 ----------
    for sat in (0, 1, 2, 3):
        if try_call(sensor.set_saturation, sat):
            measure(sensor, "sat=%d" % sat, n=15)
    try_call(sensor.set_saturation, 0)

    # ---------- 亮度 ----------
    for br in (0, 1, 2, 3):
        if try_call(sensor.set_brightness, br):
            measure(sensor, "bright=%d (sat=0)" % br, n=15)
    try_call(sensor.set_brightness, 1)

    # ---------- 对比度 ----------
    for ct in (0, 1, 2):
        if try_call(sensor.set_contrast, ct):
            measure(sensor, "contrast=%d" % ct, n=12)

    # ---------- 黑电平校正 ----------
    for bl in (0, 1):
        if try_call(sensor.set_auto_blc, bool(bl)):
            measure(sensor, "blc=%d" % bl, n=12)

    # ---------- 恢复默认 ----------
    try_call(sensor.set_saturation, 1)
    try_call(sensor.set_brightness, 1)
    try_call(sensor.set_contrast, 1)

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
