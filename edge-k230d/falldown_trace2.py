# -*- coding: utf-8 -*-
"""falldown_trace2.py —— 逐动作落盘，精确定位卡在 snap 还是 run。

与 falldown_trace.py 的差别
---------------------------
老版只在「一帧跑完」之后写一行日志，所以最后一行是 F 19 时，只能知道第 20 帧
出事了，不知道卡在 snapshot 还是 det.run()。新版把每个动作拆成三行：

    B <i>                     帧开始
    N <i> <snap_ms>           snapshot 返回了
    E <i> <infer_ms> <n> <mem> 推理返回了

卡死后回读 /sdcard/trace.txt，最后一行是什么，就卡在哪一步之后：
    最后一行是 B -> 卡在 snapshot
    最后一行是 N -> 卡在 det.run()
    最后一行是 E -> 这一帧全过，卡在下一帧

前提（2026-11-15 13:20 实测）：`nn.kpu()` 第二次初始化就会死锁，
所以本脚本**全程只 build 一次**，中途绝不 deinit / 重建。
"""

import os
import sys
import gc
import time

FRAMES = 30
KMODEL = "/sdcard/examples/kmodel/yolov5n-falldown.kmodel"
LABELS = ["Fall", "NoFall"]
ANCHORS = [10, 13, 16, 30, 33, 23, 30, 61, 62, 45,
           59, 119, 116, 90, 156, 198, 373, 326]
RGB_SIZE = [640, 360]
LOG = "/sdcard/trace2.txt"


def log(line):
    # 双写：串口 + 文件。KPU 死锁时会把大核一起拖住，msh 的 cat 也读不出文件，
    # 所以真正靠得住的是「卡死之前 PC 端已经收到的那些字节」。
    print(line)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def say(msg):
    print("[t2] " + msg)


def main():
    for p in ("/sdcard", "/sdcard/examples", "/sdcard/examples/05-AI-Demo"):
        if p not in sys.path:
            sys.path.append(p)

    try:
        os.exitpoint(os.EXITPOINT_ENABLE)
    except Exception:
        pass

    with open(LOG, "w") as f:
        f.write("BUILD " + sys.version.replace("\n", " ") + "\n")
    log("S0 boot")

    from media.sensor import Sensor, CAM_CHN_ID_0, PIXEL_FORMAT_RGB_888_PLANAR
    from media.media import MediaManager

    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    sensor.set_framesize(width=RGB_SIZE[0], height=RGB_SIZE[1], chn=CAM_CHN_ID_0)
    sensor.set_pixformat(PIXEL_FORMAT_RGB_888_PLANAR, chn=CAM_CHN_ID_0)
    MediaManager.init()
    sensor.run()
    log("S1 sensor ready")
    say("sensor ready")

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
    log("S2 build app %d ms" % (time.ticks_ms() - t0))
    say("build done")

    log("S4 loop start")
    for i in range(FRAMES):
        log("B %d" % i)                      # 帧开始
        t0 = time.ticks_ms()
        im = sensor.snapshot(chn=CAM_CHN_ID_0)
        t1 = time.ticks_ms()
        log("N %d %d" % (i, t1 - t0))        # snapshot 已返回
        res = det.run(im.to_numpy_ref())
        t2 = time.ticks_ms()
        n = len(res) if res else 0
        log("E %d %d %d %d" % (i, t2 - t1, n, gc.mem_free()))
        gc.collect()

    log("S5 loop end")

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
    say("DONE")


try:
    main()
except Exception as exc:
    try:
        log("FATAL %s: %s" % (type(exc).__name__, exc))
    except Exception:
        pass
    print("!! FATAL %s: %s" % (type(exc).__name__, exc))
