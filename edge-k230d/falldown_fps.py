# -*- coding: utf-8 -*-
"""falldown_fps.py —— T-813 稳态 FPS 实测（带进度打印，防止静默卡死）。

背景
----
`falldown_min.py` 已验证：snapshot 21 ms、推理 41~43 ms、形状 (3,360,640)。
所以 BUG-024 里那个"snapshot 阻塞"的假设是错的，取帧根本不阻塞。

昨晚 `falldown_bench.py` 跑 40 帧 75 秒零输出的原因仍未定，最可能是
**40 帧期间板子侧出了问题且没有任何中间输出**，PC 端只能干等。
这次的对策很土但有效：**每 10 帧打一行进度**。卡在第几帧，日志里直接看见。

测什么
------
- 60 帧稳态，每帧单独记 snap 和 infer 耗时
- 平均值 / 最小 / 最大，看有没有抖到离谱的帧
- 每 20 帧 gc.collect() 一次（昨晚 40 帧全程不回收，可能是崩溃诱因之一）
- 前后内存对照
"""

import os
import sys
import gc
import time

WARMUP_FRAMES = 10
BENCH_FRAMES = 60
KMODEL = "/sdcard/examples/kmodel/yolov5n-falldown.kmodel"
LABELS = ["Fall", "NoFall"]
ANCHORS = [10, 13, 16, 30, 33, 23, 30, 61, 62, 45,
           59, 119, 116, 90, 156, 198, 373, 326]
RGB_SIZE = [640, 360]


def say(msg):
    print("[fps] " + msg)


def main():
    for p in ("/sdcard", "/sdcard/examples", "/sdcard/examples/05-AI-Demo"):
        if p not in sys.path:
            sys.path.append(p)

    try:
        os.exitpoint(os.EXITPOINT_ENABLE)
    except Exception:
        pass

    from media.sensor import Sensor, CAM_CHN_ID_0, PIXEL_FORMAT_RGB_888_PLANAR
    from media.media import MediaManager

    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    sensor.set_framesize(width=RGB_SIZE[0], height=RGB_SIZE[1], chn=CAM_CHN_ID_0)
    sensor.set_pixformat(PIXEL_FORMAT_RGB_888_PLANAR, chn=CAM_CHN_ID_0)
    MediaManager.init()
    sensor.run()
    say("sensor ok")

    from falldown_detect import FallDetectionApp
    t_load0 = time.ticks_ms()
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
    t_load1 = time.ticks_ms()
    say("kmodel load %d ms" % (t_load1 - t_load0))
    det.config_preprocess()

    # 预热
    for i in range(WARMUP_FRAMES):
        im = sensor.snapshot(chn=CAM_CHN_ID_0)
        det.run(im.to_numpy_ref())
    say("warmup %d done" % WARMUP_FRAMES)

    gc.collect()
    mem0 = gc.mem_free()
    say("mem before bench=%d" % mem0)

    snaps = []
    infers = []
    hits = 0
    t_begin = time.ticks_ms()

    for i in range(BENCH_FRAMES):
        t0 = time.ticks_ms()
        im = sensor.snapshot(chn=CAM_CHN_ID_0)
        t1 = time.ticks_ms()
        res = det.run(im.to_numpy_ref())
        t2 = time.ticks_ms()
        snaps.append(t1 - t0)
        infers.append(t2 - t1)
        if res:
            hits += len(res)
        # 官方主循环每帧都 gc.collect()，这里照抄。
        # 少了这一行会在第 10~19 帧之间卡死（实测两次）。
        # 注意：不能 del im —— to_numpy_ref() 返回的是引用不是拷贝，
        # image 被回收后那个 ndarray 就悬空了。PipeLine 也是靠 self.cur_frame 一直持引用。
        gc.collect()
        # 每 10 帧报一次，卡住时这是唯一的线索；顺带看内存是否在漏
        if (i + 1) % 10 == 0:
            say("  %d/%d snap=%d infer=%d mem=%d"
                % (i + 1, BENCH_FRAMES, t1 - t0, t2 - t1, gc.mem_free()))

    t_end = time.ticks_ms()
    span = t_end - t_begin
    fps = (BENCH_FRAMES * 1000.0 / span) if span > 0 else 0.0

    say("===RESULT===")
    say("frames=%d span_ms=%d" % (BENCH_FRAMES, span))
    say("FPS=%.2f" % fps)
    say("snap avg=%.1f min=%d max=%d" % (sum(snaps) / len(snaps), min(snaps), max(snaps)))
    say("infer avg=%.1f min=%d max=%d" % (sum(infers) / len(infers), min(infers), max(infers)))
    say("det_boxes_total=%d" % hits)
    gc.collect()
    say("mem after bench=%d (delta=%d)" % (gc.mem_free(), gc.mem_free() - mem0))

    try:
        det.deinit()
        say("deinit ok")
    except Exception as e:
        say("deinit fail %s" % e)
    try:
        sensor.stop()
        MediaManager.deinit()
    except Exception as e:
        say("stop fail %s" % e)

    say("DONE")


try:
    main()
except Exception as exc:
    print("!! FATAL %s: %s" % (type(exc).__name__, exc))
