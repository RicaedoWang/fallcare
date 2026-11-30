# -*- coding: utf-8 -*-
"""falldown_min.py —— T-813 最小验证：只跑 1 帧，定位卡在哪一步。

为什么退回到 1 帧
-----------------
上一版 `falldown_bench.py` 打到 `step4 bench 40 frames` 之后就再没有输出，
75 秒都没等到 DONE。两种可能：

  a) 40 帧真的跑得很慢（< 0.53 fps），只是没跑完；
  b) 卡在第一帧 `sensor.snapshot(chn=CAM_CHN_ID_2)`。

怀疑 b 的理由：`PipeLine.create()` 里给 **两个** 通道都配了参数——
CHN_ID_0（给显示，YUV420）和 CHN_ID_2（给 AI，RGB888P）。我只配了 CHN_ID_2，
没有显示通道在消费帧，VB 缓冲池可能永远等不到帧就绪，`snapshot()` 于是永久阻塞。

所以这里把每一步都单独打时间戳，任何一步超过 3 秒就直接判卡死并退出：

    1. sensor 配置完成        -> 立刻打印
    2. 第 1 次 snapshot       -> 打印耗时（超过 3000ms 判阻塞）
    3. to_numpy_ref           -> 打印返回类型/长度
    4. 第 1 次 det.run        -> 打印耗时
    5. 再跑 4 帧              -> 打印每帧耗时

每步之后都 print，MicroPython 的 print 带换行会立即刷出，卡在哪一步一目了然。
"""

import os
import sys
import gc
import time

KMODEL = "/sdcard/examples/kmodel/yolov5n-falldown.kmodel"
LABELS = ["Fall", "NoFall"]
ANCHORS = [10, 13, 16, 30, 33, 23, 30, 61, 62, 45,
           59, 119, 116, 90, 156, 198, 373, 326]
RGB_SIZE = [640, 360]
STEP_LIMIT_MS = 3000


def say(msg):
    print("[min] " + msg)


def main():
    for p in ("/sdcard", "/sdcard/examples", "/sdcard/examples/05-AI-Demo"):
        if p not in sys.path:
            sys.path.append(p)

    try:
        os.exitpoint(os.EXITPOINT_ENABLE)
    except Exception:
        pass

    say("A start")

    from media.sensor import Sensor, CAM_CHN_ID_2, PIXEL_FORMAT_RGB_888_PLANAR
    from media.media import MediaManager
    say("B modules imported")

    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    say("C reset ok")

    sensor.set_framesize(width=RGB_SIZE[0], height=RGB_SIZE[1], chn=CAM_CHN_ID_2)
    say("D framesize ok")
    sensor.set_pixformat(PIXEL_FORMAT_RGB_888_PLANAR, chn=CAM_CHN_ID_2)
    say("E pixformat ok")

    MediaManager.init()
    say("F media init ok")
    sensor.run()
    say("G sensor run ok")

    # ---- 第 1 次 snapshot：最容易卡的地方 ----
    say("H snapshot #1 begin")
    t0 = time.ticks_ms()
    img = sensor.snapshot(chn=CAM_CHN_ID_2)
    t1 = time.ticks_ms()
    say("I snapshot #1 returned in %d ms" % (t1 - t0))
    if t1 - t0 > STEP_LIMIT_MS:
        say("WARN snapshot slow, maybe blocking")

    try:
        arr = img.to_numpy_ref()
        say("J to_numpy_ref ok type=%s" % type(arr).__name__)
        try:
            say("K shape=%s dtype=%s" % (str(arr.shape), str(arr.dtype)))
        except Exception:
            say("K shape unknown")
    except Exception as e:
        say("J to_numpy_ref FAIL %s: %s" % (type(e).__name__, e))
        return

    # ---- 加载模型 ----
    say("L load kmodel begin")
    from falldown_detect import FallDetectionApp
    t2 = time.ticks_ms()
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
    t3 = time.ticks_ms()
    say("M kmodel loaded in %d ms" % (t3 - t2))
    det.config_preprocess()
    say("N preprocess configured")

    gc.collect()
    say("O mem_free=%d" % gc.mem_free())

    # ---- 第 1 次推理 ----
    say("P infer #1 begin")
    t4 = time.ticks_ms()
    res = det.run(img.to_numpy_ref())
    t5 = time.ticks_ms()
    say("Q infer #1 done in %d ms boxes=%s" % (t5 - t4, str(len(res) if res else 0)))
    if res:
        for d in res[:3]:
            say("   det cls=%s score=%.3f" % (str(d[0]), d[1]))

    # ---- 追加 4 帧 ----
    say("R extra 4 frames begin")
    for i in range(4):
        t6 = time.ticks_ms()
        im = sensor.snapshot(chn=CAM_CHN_ID_2)
        t7 = time.ticks_ms()
        r = det.run(im.to_numpy_ref())
        t8 = time.ticks_ms()
        say("   frame %d snap=%dms infer=%dms boxes=%d"
            % (i + 1, t7 - t6, t8 - t7, len(r) if r else 0))

    say("S mem_free=%d" % gc.mem_free())

    try:
        det.deinit()
        say("T deinit ok")
    except Exception as e:
        say("T deinit FAIL %s" % e)
    try:
        sensor.stop()
        MediaManager.deinit()
        say("U sensor stopped")
    except Exception as e:
        say("U stop FAIL %s" % e)

    say("DONE")


try:
    main()
except Exception as exc:
    print("!! FATAL %s: %s" % (type(exc).__name__, exc))
