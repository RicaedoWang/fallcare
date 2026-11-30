# -*- coding: utf-8 -*-
"""falldown_trace.py —— 落盘日志版：卡死后回读 /sdcard/trace.txt 定位真实断点。

为什么要落盘
------------
前四轮实验都出现同一种现象：stdout 打到某一行就没了，既没有 Traceback，
也没有 DONE。到底是"板子死了打不出字"还是"stdout 通道堵了"，从 PC 端
看不出来。把每帧写进 SD 卡文件，卡死之后回读文件，就能看到最后一个**成功
完成**的步骤。这是唯一不依赖串口的证据来源。

日志格式（每帧一行，写完即落盘）
    F <seq> <snap_ms> <infer_ms> <mem_free>

还会记 S0..S5 六个阶段标记，用来区分卡在哪个环节：
    S1 sensor ready
    S2 build app #1
    S3 warmup done
    S4 loop start
    S5 loop end
"""

import os
import sys
import gc
import time

FRAMES = 40
KMODEL = "/sdcard/examples/kmodel/yolov5n-falldown.kmodel"
LABELS = ["Fall", "NoFall"]
ANCHORS = [10, 13, 16, 30, 33, 23, 30, 61, 62, 45,
           59, 119, 116, 90, 156, 198, 373, 326]
RGB_SIZE = [640, 360]
LOG = "/sdcard/trace.txt"


def log(line):
    with open(LOG, "a") as f:
        f.write(line + "\n")


def say(msg):
    print("[trace] " + msg)


def main():
    for p in ("/sdcard", "/sdcard/examples", "/sdcard/examples/05-AI-Demo"):
        if p not in sys.path:
            sys.path.append(p)

    try:
        os.exitpoint(os.EXITPOINT_ENABLE)
    except Exception:
        pass

    # 清空旧日志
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
    log("S2 build app #1 %d ms" % (time.ticks_ms() - t0))
    say("build done")

    log("S4 loop start")
    for i in range(FRAMES):
        try:
            os.exitpoint()
        except Exception:
            pass
        t0 = time.ticks_ms()
        im = sensor.snapshot(chn=CAM_CHN_ID_0)
        t1 = time.ticks_ms()
        res = det.run(im.to_numpy_ref())
        t2 = time.ticks_ms()
        n = len(res) if res else 0
        log("F %d %d %d %d %d" % (i, t1 - t0, t2 - t1, n, gc.mem_free()))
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


try:
    main()
except Exception as exc:
    try:
        log("FATAL %s: %s" % (type(exc).__name__, exc))
    except Exception:
        pass
    print("!! FATAL %s: %s" % (type(exc).__name__, exc))
