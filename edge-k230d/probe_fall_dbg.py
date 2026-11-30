# -*- coding: utf-8 -*-
# =============================================================================
# probe_fall_dbg.py —— 只看 falldown 模型原样输出，别的什么都不干
#
# 为什么要它：ai_mix 跑起来后人明明躺在地上，日志里 fall_score=0.00，
# 但姿态模型的框画得好好的。到底是"模型真不认"、"后处理把框算歪了"、
# 还是"阈值把框全滤掉了"，光看聚合后的一行日志分不清。
#
# 这个探针每帧打印所有候选框（类名、分数、坐标、宽高比），不做任何融合判断。
# =============================================================================
import gc
import time

import image
import nncase_runtime as nn
import ulab.numpy as np
import aicube
from media.sensor import *
from media.media import *
from libs.AI2D import Ai2d

W, H = 640, 360
# 对照组：正式脚本里 chn1 为了省内存降到 320x180，图被放大 2 倍喂给模型。
# 探针没有姿态/人脸模型、不开屏，内存富余，所以这里直接用满分辨率的 640x360。
# 如果这里能认出 Fall、320x180 认不出，那问题就是"分辨率不够"，
# 而不是判定逻辑写错了。
AI_W, AI_H = 640, 360
MF = 640
WARM = 50
FRAMES = 24
CONF = 0.20              # 比正式用的 0.30 还松，先看清楚模型到底给出了什么
NMS = 0.45
STRIDES = [8, 16, 32]
ANCHORS = [10, 13, 16, 30, 33, 23, 30, 61, 62, 45, 59, 119,
           116, 90, 156, 198, 373, 326]
LABELS = ["Fall", "NoFall"]
KM = "/sdcard/examples/kmodel/yolov5n-falldown.kmodel"


def pad_param(src, dst):
    r = min(dst[0] / src[0], dst[1] / src[1])
    return (int((dst[1] - src[1] * r) / 2.0 / r),
            int((dst[1] - src[1] * r) / 2.0 / r),
            int((dst[0] - src[0] * r) / 2.0 / r),
            int((dst[0] - src[0] * r) / 2.0 / r))


def main():
    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    sensor.set_framesize(width=AI_W, height=AI_H, chn=CAM_CHN_ID_1)
    sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_1)
    MediaManager.init()
    sensor.run()
    print("[ok] chn1 %dx%d" % (AI_W, AI_H))

    for _ in range(WARM):
        sensor.snapshot(chn=CAM_CHN_ID_1)

    kpu = nn.kpu()
    kpu.load_kmodel(KM)
    a2d = Ai2d(0)
    a2d.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                       np.uint8, np.uint8)
    t, b, l, r = pad_param([AI_W, AI_H], [MF, MF])
    a2d.pad([0, 0, 0, 0, t, b, l, r], 0, [0, 0, 0])
    a2d.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
    a2d.build([1, 3, AI_H, AI_W], [1, 3, MF, MF])
    print("[ok] falldown 就绪 pad=%d/%d，阈值 %.2f" % (t, l, CONF))

    for i in range(FRAMES):
        ai = sensor.snapshot(chn=CAM_CHN_ID_1)
        if i == 0:
            print("[size] chn1 实际 %dx%d" % (ai.width(), ai.height()))
        tf = a2d.run(ai.to_numpy_ref())
        kpu.set_input_tensor(0, tf)
        kpu.run()
        o0 = kpu.get_output_tensor(0).to_numpy()
        o1 = kpu.get_output_tensor(1).to_numpy()
        o2 = kpu.get_output_tensor(2).to_numpy()
        dets = aicube.anchorbasedet_post_process(
            o0, o1, o2, [MF, MF], [W, H], STRIDES, len(LABELS),
            CONF, NMS, ANCHORS, False)
        if not dets:
            print("[f%02d] 无候选框" % i)
        else:
            parts = []
            for d in dets:
                c = int(d[0])
                bw = d[4] - d[2]
                bh = d[5] - d[3]
                wr = bw / bh if bh > 0 else 0
                parts.append("%s %.2f [%d,%d,%d,%d] wh=%.2f"
                             % (LABELS[c], d[1], d[2], d[3], d[4], d[5], wr))
            print("[f%02d] %d 框 | %s" % (i, len(dets), " ; ".join(parts)))
        gc.collect()
        time.sleep_ms(120)

    sensor.stop()
    MediaManager.deinit()
    print("[done]")


try:
    main()
except Exception as e:
    print("[FATAL] %s: %s" % (type(e).__name__, e))
