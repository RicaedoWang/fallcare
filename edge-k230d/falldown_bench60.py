# -*- coding: utf-8 -*-
"""falldown_bench60.py —— 60 帧连续推理，一次 build 到底，中途绝不重建。

为什么是 60
-----------
2026-11-15 13:20 的实验已经证明：`nn.kpu()` 第二次初始化必定死锁，
所以「deinit + 重建」这条路是死的。但 falldown_trace2.py 在**干净启动**下
连跑 30 帧全部通过（infer 44~50 ms，Python 堆恒定 3,885,408），
这说明「连续推理 20~30 次必挂」的原结论不成立。

本脚本把帧数拉到 60，验证到底是「跟次数有关，迟早会挂」还是「只要不重建就一直跑」。

前置条件：跑之前必须 reboot 一次（tools/board_reboot.py），否则上一轮 deinit
残留的 KPU 会让本次 build 直接卡在 load_kmodel。
"""

import os
import sys
import gc
import time

FRAMES = 60
KMODEL = "/sdcard/examples/kmodel/yolov5n-falldown.kmodel"
LABELS = ["Fall", "NoFall"]
ANCHORS = [10, 13, 16, 30, 33, 23, 30, 61, 62, 45,
           59, 119, 116, 90, 156, 198, 373, 326]
RGB_SIZE = [640, 360]
LOG = "/sdcard/bench60.txt"


def log(line):
    # 串口 + 文件双写：KPU 死锁会拖死大核，msh 的 cat 也读不出文件，
    # 真正靠得住的是卡死之前 PC 端已经收到的字节。
    print(line)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def main():
    for p in ("/sdcard", "/sdcard/examples", "/sdcard/examples/05-AI-Demo"):
        if p not in sys.path:
            sys.path.append(p)

    try:
        os.exitpoint(os.EXITPOINT_ENABLE)
    except Exception:
        pass

    with open(LOG, "w") as f:
        f.write("bench60 start\n")

    from media.sensor import Sensor, CAM_CHN_ID_0, PIXEL_FORMAT_RGB_888_PLANAR
    from media.media import MediaManager

    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    sensor.set_framesize(width=RGB_SIZE[0], height=RGB_SIZE[1], chn=CAM_CHN_ID_0)
    sensor.set_pixformat(PIXEL_FORMAT_RGB_888_PLANAR, chn=CAM_CHN_ID_0)
    MediaManager.init()
    sensor.run()
    log("S1 sensor ready")

    from falldown_detect import FallDetectionApp
    t0 = time.ticks_ms()
    det = FallDetectionApp(
        kmodel_path=KMODEL,
        model_input_size=[640, 640],
        labels=LABELS,
        anchors=ANCHORS,
        confidence_threshold=0.3,
        nms_threshold=0.45,
        nms_option=False,
        strides=[8, 16, 32],
        rgb888p_size=RGB_SIZE,
        display_size=RGB_SIZE,
        debug_mode=0,
    )
    det.config_preprocess()
    build_ms = time.ticks_ms() - t0
    log("S2 build %d ms | pyheap %d" % (build_ms, gc.mem_free()))

    snaps = []
    infers = []
    hits = 0
    t_begin = time.ticks_ms()

    for i in range(FRAMES):
        t0 = time.ticks_ms()
        im = sensor.snapshot(chn=CAM_CHN_ID_0)
        t1 = time.ticks_ms()
        res = det.run(im.to_numpy_ref())
        t2 = time.ticks_ms()
        snaps.append(t1 - t0)
        infers.append(t2 - t1)
        n = len(res) if res else 0
        hits += n
        log("B %d %d %d %d %d" % (i, t1 - t0, t2 - t1, n, gc.mem_free()))
        gc.collect()

    span = time.ticks_ms() - t_begin
    log("S5 loop end | span %d ms | fps %.2f" % (span, FRAMES * 1000.0 / span))
    log("snap avg %.1f min %d max %d" % (sum(snaps) / len(snaps), min(snaps), max(snaps)))
    log("infer avg %.1f min %d max %d" % (sum(infers) / len(infers), min(infers), max(infers)))
    log("boxes_total %d | mem %d" % (hits, gc.mem_free()))

    try:
        det.deinit()
        log("S6 deinit ok")
    except Exception as e:
        log("S6 deinit fail %s" % e)
    try:
        sensor.stop()
        MediaManager.deinit()
        log("S7 stop ok")
    except Exception as e:
        log("S7 stop fail %s" % e)

    log("DONE")


try:
    main()
except Exception as exc:
    try:
        log("FATAL %s: %s" % (type(exc).__name__, exc))
    except Exception:
        pass
    print("!! FATAL %s: %s" % (type(exc).__name__, exc))
