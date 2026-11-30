# -*- coding: utf-8 -*-
"""falldown_fps2.py —— 60 帧稳态，每 10 帧重建一次推理实例。

已验证的对照
------------
| 脚本              | 内容                  | 结果                        |
|-------------------|----------------------|-----------------------------|
| snap_c0.py        | 60 次纯取帧           | 全通，均 11.6 ms            |
| snap_slow.py      | 80 次纯取帧，24 fps   | 全通，3.3 秒，零卡死        |
| falldown_min.py   | 取帧 + 推理 5 次      | 全通                        |
| falldown_fps.py   | 取帧 + 推理 60 次     | 20~30 次之间卡住（两次）    |

结论：纯取帧在 24 fps 下毫无问题（排除"消费慢于生产"），卡死是推理侧
某类资源随推理次数累积所致。Python 堆是稳定的（mem 只在 3873K 上下小幅波动），
所以泄漏大概率在 C 侧（KPU / ai2d 的 tensor 池）。

本脚本验证一个假设
------------------
如果是 C 侧资源在 deinit 时不释放，那 **deinit + 重建** 应该能把计数清零。
每 10 帧重建一次，理论上永远不会撞到 20~30 次那道墙。

代价：每次重建要重载 kmodel（实测 472~477 ms）。
10 帧摊一次 = 平均 +48 ms/帧，总平均约 92 ms/帧 ≈ 11 fps。
如果这条能跑通 60 帧，就有了一个**可用的连续运行方案**：
UART 那条链路本来只有 5~7 fps，11 fps 的推理能力已经够用。

若这条也卡死 -> 说明 deinit 释放不了那块资源，只能退到
"短突发"方案：每次演示抓 1 帧推理 1 次，推理完立刻 deinit。
"""

import os
import sys
import gc
import time

BENCH_FRAMES = 60
REINIT_EVERY = 10
KMODEL = "/sdcard/examples/kmodel/yolov5n-falldown.kmodel"
LABELS = ["Fall", "NoFall"]
ANCHORS = [10, 13, 16, 30, 33, 23, 30, 61, 62, 45,
           59, 119, 116, 90, 156, 198, 373, 326]
RGB_SIZE = [640, 360]


def say(msg):
    print("[fps2] " + msg)


def build():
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
    return det, time.ticks_ms() - t0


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

    det, cost = build()
    say("build #1 %d ms" % cost)

    gc.collect()
    mem0 = gc.mem_free()
    say("mem before=%d" % mem0)

    snaps = []
    infers = []
    rebuilds = 1
    hits = 0
    t_begin = time.ticks_ms()

    for i in range(BENCH_FRAMES):
        try:
            os.exitpoint()
        except Exception:
            pass

        t0 = time.ticks_ms()
        im = sensor.snapshot(chn=CAM_CHN_ID_0)
        t1 = time.ticks_ms()
        res = det.run(im.to_numpy_ref())
        t2 = time.ticks_ms()
        snaps.append(t1 - t0)
        infers.append(t2 - t1)
        if res:
            hits += len(res)

        if (i + 1) % REINIT_EVERY == 0:
            say("  %d/%d snap=%d infer=%d mem=%d"
                % (i + 1, BENCH_FRAMES, t1 - t0, t2 - t1, gc.mem_free()))
            # 定期重建，把 C 侧累积的东西清零
            try:
                det.deinit()
            except Exception as e:
                say("  deinit fail %s" % e)
            del res, im
            gc.collect()
            det, cost = build()
            rebuilds += 1
            say("  rebuilt #%d %d ms mem=%d" % (rebuilds, cost, gc.mem_free()))

    t_end = time.ticks_ms()
    span = t_end - t_begin
    fps = (BENCH_FRAMES * 1000.0 / span) if span > 0 else 0.0

    say("===RESULT===")
    say("frames=%d span_ms=%d rebuilds=%d" % (BENCH_FRAMES, span, rebuilds))
    say("FPS_incl_rebuild=%.2f" % fps)
    say("snap avg=%.1f min=%d max=%d" % (sum(snaps) / len(snaps), min(snaps), max(snaps)))
    say("infer avg=%.1f min=%d max=%d" % (sum(infers) / len(infers), min(infers), max(infers)))
    say("det_boxes_total=%d" % hits)
    gc.collect()
    say("mem after=%d (delta=%d)" % (gc.mem_free(), gc.mem_free() - mem0))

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
