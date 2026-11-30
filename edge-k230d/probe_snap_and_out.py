"""probe_snap_and_out.py —— 一次拿两样东西：
  1) 存一张 640x360 的 JPEG 到 /sdcard/probe_cam.jpg（看镜头到底拍到什么）
  2) 打印 yolov8n-pose 输出 tensor 的真实数值分布（看是不是全 0/垃圾）

分开跑逻辑会互相干扰（sensor 只能 init 一次），所以合在一起。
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
N = 3

sensor = Sensor(width=1280, height=960)
sensor.reset()
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_0)
MediaManager.init()
sensor.run()

# 先存一张图，越早越好（趁人还在镜头前）
img = sensor.snapshot(chn=CAM_CHN_ID_0)
jpg = img.compress(quality=85)
with open("/sdcard/probe_cam.jpg", "wb") as f:
    f.write(jpg)
print("[snap] /sdcard/probe_cam.jpg %d B" % len(jpg))

kpu = nn.kpu()
kpu.load_kmodel("/sdcard/examples/kmodel/yolov8n-pose.kmodel")
ai2d = Ai2d(0)
ai2d.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                    np.uint8, np.uint8)
ai2d.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
ai2d.build([1, 3, H, W], [1, 3, MS, MS])

for i in range(N):
    img = sensor.snapshot(chn=CAM_CHN_ID_0)
    np_in = img.to_numpy_ref()
    tensor = ai2d.run(np_in)
    kpu.set_input_tensor(0, tensor)
    kpu.run()
    out = kpu.get_output_tensor(0).to_numpy()

    if i == 0:
        print("  out.shape =", out.shape, "out.dtype =", out.dtype)
        flat = out.reshape(-1)
        n = flat.shape[0]
        print("  flat 元素数 =", n)
        mx = np.max(flat)
        mn = np.min(flat)
        print("  min = %.4f  max = %.4f" % (mn, mx))
        # 统计非零个数与分布（ulab 没有 np.count_nonzero，手工切片统计）
        nz = 0
        gt50 = 0
        gt100 = 0
        step = max(1, n // 2000)
        sampled = 0
        for k in range(0, n, step):
            v = flat[k]
            sampled += 1
            if v != 0:
                nz += 1
            if v > 50:
                gt50 += 1
            if v > 100:
                gt100 += 1
        print("  抽样 %d 点：非零 %d，>50 有 %d，>100 有 %d"
              % (sampled, nz, gt50, gt100))

    res = aidemo.person_kp_postprocess(out, [H, W], [MS, MS], 0.2, 0.5)
    nb = len(res[0]) if res[0] else 0
    print("帧%d 框=%d" % (i, nb))
    if nb > 0:
        print("   boxes =", res[0])
        kps = res[1][0]
        print("   kp shape =", len(kps), "x", len(kps[0]))
        confs = [kps[k][2] for k in range(min(17, len(kps)))]
        print("   17 点置信 =", ["%.2f" % c for c in confs])
    gc.collect()

sensor.stop()
MediaManager.deinit()
print("done")
