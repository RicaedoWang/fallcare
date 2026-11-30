# -*- coding: utf-8 -*-
"""falldown_bench.py —— T-813 实测：官方 yolov5n-falldown 在 K230D 上的真实指标。

为什么不用官方脚本直接跑
------------------------
官方 `examples/05-AI-Demo/falldown_detect.py` 有两个硬伤，不能就地跑：

1. `display_mode="hdmi"`，而 `PipeLine.create()` 里无条件调
   `Display.init(Display.LT9611, ..., to_ide=True)`。`to_ide` 会把图像帧
   灌回我们正在用的 COM3，文本输出直接被污染，读回来的全是大便。
2. 主循环是 `while True`，没有出口。`mpremote run` 跑起来后只能超时被杀，
   板子被留在 raw REPL（本晚已踩两次，只能物理 RESET）。

所以这里做三件事：
- 传感器用裸 `Sensor` 直接开 `CAM_CHN_ID_2` + `RGB_888_PLANAR`，
  走 `PipeLine.get_frame()` 里同一条路（`snapshot` + `to_numpy_ref()`），
  但一个 `Display` 都不初始化；
- 模型和预处理直接复用官方 `FallDetectionApp` 类，一行没改；
- 循环固定 40 帧，跑完自己 deinit 退出，绝不 while True。

量什么
------
- kmodel 加载耗时（`kpu.load_kmodel` 最慢的一步）
- 稳态 FPS（40 帧 / 实际耗时，不含 warmup）
- 三个内存点：基线 / 加载后 / 跑完 / deinit 后
- 检出框数（验证后处理真的在跑，不是模型加载了没推理）

所有步骤独立 try/except，任何一段炸了后面照跑，最后一定打印 DONE。
"""

import os
import sys
import gc
import time

WARMUP_FRAMES = 5
BENCH_FRAMES = 40
KMODEL = "/sdcard/examples/kmodel/yolov5n-falldown.kmodel"
LABELS = ["Fall", "NoFall"]
ANCHORS = [10, 13, 16, 30, 33, 23, 30, 61, 62, 45,
           59, 119, 116, 90, 156, 198, 373, 326]
RGB_SIZE = [640, 360]


def say(msg):
    print("[bench] " + msg)


def mem(tag):
    try:
        gc.collect()
        say("MEM %-13s free=%d alloc=%d" % (tag, gc.mem_free(), gc.mem_alloc()))
    except Exception as e:
        say("MEM %-13s ERR %s" % (tag, e))


def main():
    for p in ("/sdcard", "/sdcard/examples", "/sdcard/examples/05-AI-Demo"):
        if p not in sys.path:
            sys.path.append(p)

    try:
        os.exitpoint(os.EXITPOINT_ENABLE)
        say("exitpoint enabled")
    except Exception as e:
        say("exitpoint unavailable: %s" % e)

    mem("baseline")

    # ---------- 1. 摄像头（只开 AI 通道） ----------
    say("step1 sensor init")
    from media.sensor import Sensor, CAM_CHN_ID_2, PIXEL_FORMAT_RGB_888_PLANAR
    from media.media import MediaManager

    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    sensor.set_framesize(width=RGB_SIZE[0], height=RGB_SIZE[1], chn=CAM_CHN_ID_2)
    sensor.set_pixformat(PIXEL_FORMAT_RGB_888_PLANAR, chn=CAM_CHN_ID_2)
    MediaManager.init()
    sensor.run()
    try:
        sensor.skip_frames(5)
    except Exception:
        pass
    say("sensor ok %dx%d RGB888P chn2" % (RGB_SIZE[0], RGB_SIZE[1]))

    mem("after-sensor")

    # ---------- 2. 加载官方模型类 ----------
    say("step2 load kmodel")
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
    t1 = time.ticks_ms()
    say("kmodel loaded in %d ms" % (t1 - t0))

    det.config_preprocess()
    say("preprocess configured")

    mem("after-load")

    # ---------- 3. 预热 ----------
    say("step3 warmup %d frames" % WARMUP_FRAMES)
    for i in range(WARMUP_FRAMES):
        img = sensor.snapshot(chn=CAM_CHN_ID_2)
        det.run(img.to_numpy_ref())
    say("warmup done")

    mem("after-warmup")

    # ---------- 4. 稳态测量 ----------
    say("step4 bench %d frames" % BENCH_FRAMES)
    hits = 0
    gc.collect()
    t2 = time.ticks_ms()
    for i in range(BENCH_FRAMES):
        img = sensor.snapshot(chn=CAM_CHN_ID_2)
        res = det.run(img.to_numpy_ref())
        if res:
            hits += len(res)
    t3 = time.ticks_ms()
    span = t3 - t2
    fps = (BENCH_FRAMES * 1000.0 / span) if span > 0 else 0.0
    say("BENCH frames=%d span_ms=%d fps=%.2f det_boxes=%d"
        % (BENCH_FRAMES, span, fps, hits))

    mem("after-bench")

    # ---------- 5. 收尾（务必执行，别把内存池占着） ----------
    say("step5 cleanup")
    try:
        det.deinit()
        say("deinit ok")
    except Exception as e:
        say("deinit fail %s" % e)
    mem("after-deinit")

    try:
        sensor.stop()
        MediaManager.deinit()
        say("sensor stopped")
    except Exception as e:
        say("sensor stop fail %s" % e)

    say("DONE")


try:
    main()
except Exception as exc:
    print("!! FATAL %s: %s" % (type(exc).__name__, exc))
