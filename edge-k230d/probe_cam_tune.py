# -*- coding: utf-8 -*-
"""
相机色彩诊断：判断"画面发紫"是环境真有洋红光源，还是 ISP 自动白平衡（AWB）没收敛。

判据：
  - 关掉 AWB（增益锁死）后 RGB 依然 R/B 高、G 极低  -> 环境真的缺绿光（洋红光源）
  - 关掉 AWB 后色彩变正常，开回来又变紫             -> AWB 算法在低照度下跑飞
  - 两档都正常                                      -> 是 AE 曝光不足导致的黑位偏色

只做统计，不上屏、不推流，跑完自动退出。板子卡死只能物理复位，MAX_FRAMES 是保险丝。
"""

import os
import gc
import time

import ulab.numpy as np
from media.sensor import *
from media.media import *

# ============================ 配置 ============================
W, H = 640, 360
MAX_FRAMES = 900
STEP = 16                   # 抽样步长，1/256 像素足够代表整体色彩
WARM = 30                   # 每档前先丢的帧数，等 AE/AWB 收敛

_SENSOR = None


def rgb_of(a):
    """返回 (r, g, b) 抽样均值，失败返回 None。"""
    try:
        shp = a.shape
        if len(shp) == 2:
            # RGBP888 有时是 (H, W*3)，先 reshape 成 (H, W, 3)
            a = a.reshape((H, W, 3))
        sub = a[::STEP, ::STEP]
        r = float(np.mean(sub[:, :, 0]))
        g = float(np.mean(sub[:, :, 1]))
        b = float(np.mean(sub[:, :, 2]))
        return r, g, b
    except Exception as e:
        print("   [err] rgb_of: %s" % e)
        return None


def measure(sensor, tag, n=WARM):
    """丢 n 帧让 AE/AWB 收敛，然后统计 10 帧取均值。"""
    for _ in range(n):
        sensor.snapshot(chn=CAM_CHN_ID_1)
    acc = [0.0, 0.0, 0.0]
    got = 0
    for _ in range(10):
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
    mx = max(r, g, b) or 1.0
    print("[%s] R=%.1f G=%.1f B=%.1f | 归一 R=%.2f G=%.2f B=%.2f | 亮度=%.1f"
          % (tag, r, g, b, r / mx, g / mx, b / mx, (r + g + b) / 3.0))
    return (r, g, b)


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

    # ---------- 1. 摸清 API ----------
    names = [n for n in dir(sensor)
             if n.startswith("set_") or "whitebal" in n.lower() or "exposure" in n.lower()]
    print("[api] %s" % names)

    img = sensor.snapshot(chn=CAM_CHN_ID_1)
    a = img.to_numpy_ref()
    try:
        print("[shape] %s dtype=%s" % (a.shape, a.dtype))
    except Exception:
        print("[shape] 取不到 shape")

    # ---------- 2. 各档位统计 ----------
    measure(sensor, "A 默认(自动AWB+AE)")

    # 关 AWB：增益锁在当前值。若色彩恢复正常 -> AWB 跑飞
    try:
        sensor.set_auto_whitebal(False)
        print("[ok] set_auto_whitebal(False)")
        measure(sensor, "B 关AWB(锁当前增益)")
    except Exception as e:
        print("[err] set_auto_whitebal(False): %s" % e)

    # 重开 AWB，看是否回到紫色
    try:
        sensor.set_auto_whitebal(True)
        print("[ok] set_auto_whitebal(True)")
        measure(sensor, "C 重开AWB")
    except Exception as e:
        print("[err] set_auto_whitebal(True): %s" % e)

    # 手动给一组偏绿的增益（G 抬起来），看 G 通道能否拉回
    for gain in ((1.0, 2.5, 1.0), (0.8, 3.5, 0.8), (2.0, 2.0, 2.0)):
        try:
            sensor.set_auto_whitebal(False, gain)
            print("[ok] 手动增益 %s" % (gain,))
            measure(sensor, "D 手动%s" % (gain,), n=15)
        except Exception as e:
            print("[err] 手动增益 %s: %s" % (gain, e))
            break

    # 曝光：如果亮度太低，先看能不能手动拉长曝光
    try:
        sensor.set_auto_exposure(False, 20000)
        print("[ok] set_auto_exposure(False, 20000us)")
        measure(sensor, "E 固定曝光20ms", n=15)
    except Exception as e:
        print("[err] set_auto_exposure: %s" % e)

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
