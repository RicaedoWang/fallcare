"""probe_dual_timing.py —— 把双通道每一帧的每一步都掐表，找出卡在哪。

上一版 pose_stream 跑到第 7 帧就不动了，日志里没有任何异常。
既然不抛异常，那就是某个调用在阻塞等资源 —— 只能是下面五步之一：
   取帧 chn0 / 取帧 chn1 / ai2d / kpu.run / compress
这一版逐帧打印分段时间，卡住时最后打印的那一行就是凶手。
"""

import gc
import time

import nncase_runtime as nn
import ulab.numpy as np
from media.sensor import *
from media.media import *
from libs.AI2D import Ai2d
import aidemo

W, H = 640, 360
MS = 320
WARM = 50
N = 12


def log(msg):
    print("[t] " + msg)


sensor = Sensor(width=1280, height=960)
sensor.reset()
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_1)
sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_1)
MediaManager.init()
sensor.run()
log("双通道已起")

t = time.ticks_ms()
for i in range(WARM):
    sensor.snapshot(chn=CAM_CHN_ID_0)
log("预热 %d 帧 %d ms" % (WARM, time.ticks_ms() - t))

kpu = nn.kpu()
kpu.load_kmodel("/sdcard/examples/kmodel/yolov8n-pose.kmodel")
ai2d = Ai2d(0)
ai2d.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                    np.uint8, np.uint8)
ai2d.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
ai2d.build([1, 3, H, W], [1, 3, MS, MS])
log("模型就绪")

for i in range(N):
    log("帧%d 开始" % i)
    a = time.ticks_ms()
    img = sensor.snapshot(chn=CAM_CHN_ID_0)
    b = time.ticks_ms()
    log("  取帧chn0 %d ms" % (b - a))

    ai = sensor.snapshot(chn=CAM_CHN_ID_1)
    c = time.ticks_ms()
    log("  取帧chn1 %d ms" % (c - b))

    np_in = ai.to_numpy_ref()
    tensor = ai2d.run(np_in)
    d = time.ticks_ms()
    log("  ai2d %d ms" % (d - c))

    kpu.set_input_tensor(0, tensor)
    kpu.run()
    out = kpu.get_output_tensor(0).to_numpy()
    e = time.ticks_ms()
    log("  kpu %d ms" % (e - d))

    res = aidemo.person_kp_postprocess(out, [W, H], [MS, MS], 0.25, 0.45)
    nbox = len(res[0]) if res[0] else 0
    f = time.ticks_ms()
    log("  后处理 %d ms 框=%d" % (f - e, nbox))

    if nbox:
        try:
            b0 = res[0][0]
            img.draw_rectangle(int(b0[0]), int(b0[1]),
                               int(b0[2] - b0[0]), int(b0[3] - b0[1]),
                               color=(0, 255, 0), thickness=3)
        except Exception as ex:
            log("  draw 失败 %s" % ex)
    g = time.ticks_ms()
    log("  画框 %d ms" % (g - f))

    jpg = img.compress(quality=40)
    h = time.ticks_ms()
    log("  compress %d ms -> %d B" % (h - g, len(jpg)))
    gc.collect()

print("=" * 40)
print("12 帧全部完成，没有阻塞")
sensor.stop()
MediaManager.deinit()
print("done")
