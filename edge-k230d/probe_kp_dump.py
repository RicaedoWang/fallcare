"""probe_kp_dump.py —— 同一帧里同时导出「画面」和「17 个关键点坐标」。

为什么要这一步：
  30/30 命中、置信 0.98，检测本身已经通了。但 box 返回像是
  [20, 0, 300, 620]，在 640x360 的画面里 y 能到 620，说明坐标系
  不是我以为的那个。画骨架前必须把「模型坐标 -> 画面坐标」的
  换算关系确定下来，否则骨架会画到屏幕外面去。

做法：预热后取一帧，先压 JPEG 吐出去（RGBP888 压图能不能用一并验证），
      再把同一帧的 box + 17 个点原样打印。拿到两边就能自己算比例。
"""

import gc
import time
import ubinascii

import nncase_runtime as nn
import ulab.numpy as np
from media.sensor import *
from media.media import *
from libs.AI2D import Ai2d
import aidemo

W, H = 640, 360
MS = 320
WARM = 60

sensor = Sensor(width=1280, height=960)
sensor.reset()
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_0)
MediaManager.init()
sensor.run()
for i in range(WARM):
    sensor.snapshot(chn=CAM_CHN_ID_0)

kpu = nn.kpu()
kpu.load_kmodel("/sdcard/examples/kmodel/yolov8n-pose.kmodel")
ai2d = Ai2d(0)
ai2d.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                    np.uint8, np.uint8)
ai2d.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
ai2d.build([1, 3, H, W], [1, 3, MS, MS])

img = sensor.snapshot(chn=CAM_CHN_ID_0)
np_in = img.to_numpy_ref()
tensor = ai2d.run(np_in)
kpu.set_input_tensor(0, tensor)
kpu.run()
out = kpu.get_output_tensor(0).to_numpy()

res = aidemo.person_kp_postprocess(out, [H, W], [MS, MS], 0.2, 0.5)
nb = len(res[0]) if res[0] else 0
print("[box] 人数 =", nb)
if nb:
    b = res[0][0]
    print("[box] 原始值 =", b, " len =", len(b))
    kps = res[1][0]
    print("[kp] 行数 =", len(kps), " 列数 =", len(kps[0]))
    for k in range(len(kps)):
        v = kps[k]
        print("  kp%-2d x=%8.2f y=%8.2f s=%.3f" % (k, v[0], v[1], v[2]))

# 顺便验证 RGBP888 预热之后 compress 是否正常
t0 = time.ticks_ms()
jpg = img.compress(quality=60)
print("[jpg] %d B  compress 耗时 %d ms" % (len(jpg), time.ticks_ms() - t0))
b64 = ubinascii.b2a_base64(jpg).decode().replace("\n", "")
for i in range(0, len(b64), 100):
    print("B64:" + b64[i:i + 100])
print("END")

sensor.stop()
MediaManager.deinit()
print("done")
