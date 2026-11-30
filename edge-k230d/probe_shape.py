"""probe_shape.py —— 只问一件事：to_numpy_ref() 到底吐出来什么形状。

这决定 ai2d 的 build() 参数对不对。
如果它是 (3,H,W) 而我按 flat 处理，ai2d 收到的就是错位的字节流，
模型自然什么都看不见——那 25 帧 0 框就一点不奇怪了。
"""

import nncase_runtime as nn
import ulab.numpy as np
from media.sensor import *
from media.media import *
from libs.AI2D import Ai2d

W, H = 640, 360
MS = 320

sensor = Sensor(width=1280, height=960)
sensor.reset()
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_0)
MediaManager.init()
sensor.run()

img = sensor.snapshot(chn=CAM_CHN_ID_0)
print("[img] %dx%d" % (img.width(), img.height()))

arr = img.to_numpy_ref()
print("[arr] type =", type(arr))
try:
    print("[arr] shape =", arr.shape)
except Exception as e:
    print("[arr] 无 shape:", e)
try:
    print("[arr] len =", len(arr))
except Exception as e:
    print("[arr] 无 len:", e)
try:
    print("[arr] dtype =", arr.dtype)
except Exception as e:
    print("[arr] 无 dtype:", e)

# 逐层下探，看维度到底几层
a = arr
for depth in range(4):
    try:
        print("  depth%d: type=%s len=%s" % (depth, type(a).__name__, len(a)))
        a = a[0]
    except Exception as e:
        print("  depth%d: 下探失败 %s" % (depth, e))
        break

# 拿一个真正的标量出来（下探到底之后再取）
def scalar_at(idx):
    a = arr
    for _ in range(4):
        try:
            n = len(a)
        except Exception:
            return a
        if n == 0:
            return 0
        a = a[idx % n]
    return a

vals = [scalar_at(i) for i in (0, 100, 1000, 50000, 200000, 400000)]
print("[采样] 若干位置的原值 =", vals)

# ai2d 试两种 build 方式，看哪种不抛错
print("=== ai2d build 测试 ===")
for name, src_shape in (("NCHW", [1, 3, H, W]), ("NHWC", [1, H, W, 3])):
    try:
        a2 = Ai2d(0)
        a2.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                          np.uint8, np.uint8)
        a2.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
        a2.build(src_shape, [1, 3, MS, MS])
        print("  %s build ok" % name)
        try:
            t = a2.run(arr)
            print("  %s run ok, tensor type=%s" % (name, type(t).__name__))
        except Exception as e:
            print("  %s run 失败: %s: %s" % (name, type(e).__name__, e))
    except Exception as e:
        print("  %s build 失败: %s: %s" % (name, type(e).__name__, e))

sensor.stop()
MediaManager.deinit()
print("done")
