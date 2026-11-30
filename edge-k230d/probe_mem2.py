# -*- coding: utf-8 -*-
# =============================================================================
# probe_mem2.py —— 复刻 ai_mix 的完整初始化，逐级称内存
#
# 目的：之前认定"chn1=640x360 把堆吃到 1.06MB 导致首帧卡死"，但 probe_mem
# 实测发现相机缓冲根本不占 Python 堆（3822->3821 KB）。所以那 2.6 MB 是
# 别的什么东西吃掉的，必须一级一级称出来，不能再靠猜。
#
# 顺序严格照抄 ai_mix：sensor 配置 -> Display.init -> MediaManager.init ->
# sensor.run -> 预热 -> 三个模型。中途崩了，日志最后一行就是凶手。
# =============================================================================
import gc
import time

import image
import nncase_runtime as nn
import ulab.numpy as np
import aicube
from media.sensor import *
from media.media import *
from media.display import *
from machine import FPIOA, Pin, UART
from libs.AI2D import Ai2d

W, H = 640, 360
AI_W, AI_H = 640, 360       # 要验证的就是这个：跟画面同尺寸，不缩放
MP = 320
MF = 640
WARM = 40
BL_PIN = 5
KM_POSE = "/sdcard/examples/kmodel/yolov8n-pose.kmodel"
KM_FALL = "/sdcard/examples/kmodel/yolov5n-falldown.kmodel"
KM_FACE = "/sdcard/examples/kmodel/face_detection_320.kmodel"
FACE_ANCHOR_FILE = "/sdcard/examples/utils/prior_data_320.bin"


def mem(tag):
    gc.collect()
    print("[mem] %-30s %5d KB" % (tag, gc.mem_free() // 1024))


def main():
    mem("起点")

    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
    sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
    sensor.set_framesize(width=AI_W, height=AI_H, chn=CAM_CHN_ID_1)
    sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_1)
    mem("相机配置完")

    Display.init(Display.ST7701, to_ide=False)
    fpioa = FPIOA()
    fpioa.set_function(BL_PIN, getattr(fpioa, "GPIO%d" % BL_PIN))
    Pin(BL_PIN, Pin.OUT, pull=Pin.PULL_DOWN, drive=7).value(1)
    print("[ok] 屏 %dx%d" % (Display.width(), Display.height()))
    mem("Display.init + 背光")

    try:
        MediaManager.init()
    except Exception as e:
        print("[info] MediaManager.init: %s" % e)
    mem("MediaManager.init")
    sensor.run()
    mem("sensor.run")
    print("[ok] chn0 %dx%d RGB565 / chn1 %dx%d RGBP888" % (W, H, AI_W, AI_H))

    for _ in range(WARM):
        sensor.snapshot(chn=CAM_CHN_ID_0)
    mem("预热 %d 帧（chn0）" % WARM)

    kpu_p = nn.kpu()
    kpu_p.load_kmodel(KM_POSE)
    a2d_p = Ai2d(0)
    a2d_p.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                         np.uint8, np.uint8)
    a2d_p.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
    a2d_p.build([1, 3, AI_H, AI_W], [1, 3, MP, MP])
    mem("pose 模型 + ai2d")

    kpu_f = nn.kpu()
    kpu_f.load_kmodel(KM_FALL)
    a2d_f = Ai2d(0)
    a2d_f.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                         np.uint8, np.uint8)
    a2d_f.pad([0, 0, 0, 0, 0, 0, 0, 0], 0, [0, 0, 0])
    a2d_f.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
    a2d_f.build([1, 3, AI_H, AI_W], [1, 3, MF, MF])
    mem("falldown 模型 + ai2d")

    kpu_d = nn.kpu()
    kpu_d.load_kmodel(KM_FACE)
    a2d_d = Ai2d(0)
    a2d_d.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                         np.uint8, np.uint8)
    a2d_d.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
    a2d_d.build([1, 3, AI_H, AI_W], [1, 3, MP, MP])
    mem("face 模型 + ai2d")

    fa = np.fromfile(FACE_ANCHOR_FILE, dtype=np.float).reshape((4200, 4))
    mem("face anchors (4200x4)")
    print("[anchors] shape=%s" % str(fa.shape))

    # 真正跑一帧全链路，看会不会在 C 层卡住
    for i in range(3):
        t0 = time.ticks_ms()
        img = sensor.snapshot(chn=CAM_CHN_ID_0)
        ai = sensor.snapshot(chn=CAM_CHN_ID_1)
        npr = ai.to_numpy_ref()

        tf = a2d_p.run(npr)
        kpu_p.set_input_tensor(0, tf)
        kpu_p.run()
        kpu_p.get_output_tensor(0).to_numpy()

        tf = a2d_f.run(npr)
        kpu_f.set_input_tensor(0, tf)
        kpu_f.run()
        for k in range(3):
            kpu_f.get_output_tensor(k).to_numpy()

        tf = a2d_d.run(npr)
        kpu_d.set_input_tensor(0, tf)
        kpu_d.run()
        for k in range(9):          # face_detection_320 有 9 个输出头
            kpu_d.get_output_tensor(k).to_numpy()

        Display.show_image(img)
        jpg = img.compress(quality=80)
        dt = time.ticks_ms() - t0
        print("[frame %d] %d ms  jpg=%dB  gc=%dKB"
              % (i, dt, len(jpg), gc.mem_free() // 1024))

    mem("三帧全链路之后")

    sensor.stop()
    try:
        Display.deinit()
    except Exception:
        pass
    try:
        MediaManager.deinit()
    except Exception:
        pass
    mem("清理后")
    print("[done] 640x360 + 三模型 + 屏 存活")


try:
    main()
except Exception as e:
    print("[FATAL] %s: %s" % (type(e).__name__, e))
