"""probe_pose_320.py —— 用 320x320 原生分辨率直喂 yolov8n-pose。

背景：官方 person_keypoint_detect.py 把 sensor 配成 320x320，不做任何缩放。
我们现在是 640x360 -> ai2d 缩到 320x320，横竖比被改成了 1:2 和 1:1.125，
一个站着的人会被压成又窄又高的怪形，YOLO 认不出来非常正常。

所以这版走官方路线：sensor 双通道
   chn0 = 640x360（留给推流）
   chn1 = 320x320（直接喂 KPU，零缩放、零形变）
如果这版能出框，就证明「形变」是命中 0 的真凶。
"""

import gc
import time

import nncase_runtime as nn
import ulab.numpy as np
from media.sensor import *
from media.media import *
import aidemo

W, H = 640, 360
MS = 320
N = 15

sensor = Sensor(width=1280, height=960)
sensor.reset()
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_0)
try:
    sensor.set_framesize(width=MS, height=MS, chn=CAM_CHN_ID_1)
    sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_1)
    print("[ok] chn1 = %dx%d" % (MS, MS))
except Exception as e:
    print("[warn] chn1 设置失败:", type(e).__name__, e)
MediaManager.init()
sensor.run()

kpu = nn.kpu()
kpu.load_kmodel("/sdcard/examples/kmodel/yolov8n-pose.kmodel")
print("[ok] 模型已载入")

hit = 0
best = 0.0
for i in range(N):
    t0 = time.ticks_ms()
    img = sensor.snapshot(chn=CAM_CHN_ID_1)
    arr = img.to_numpy_ref()
    if i == 0:
        print("   输入 shape =", arr.shape)
    tensor = nn.from_numpy(arr)
    kpu.set_input_tensor(0, tensor)
    kpu.run()
    out = kpu.get_output_tensor(0).to_numpy()
    t1 = time.ticks_ms()

    if i == 0:
        print("   out.shape =", out.shape, " max = %.2f" % np.max(out.reshape(-1)))

    res = aidemo.person_kp_postprocess(out, [MS, MS], [MS, MS], 0.2, 0.5)
    nb = len(res[0]) if res[0] else 0
    if nb > 0:
        hit += 1
        kps = res[1][0]
        confs = [kps[k][2] for k in range(min(17, len(kps)))]
        m = max(confs)
        if m > best:
            best = m
        print("帧%-2d %dms 框=%d 最高点=%.2f box=%s"
              % (i, t1 - t0, nb, m, res[0][0]))
    else:
        print("帧%-2d %dms 框=0" % (i, t1 - t0))
    gc.collect()

print("=" * 40)
print("命中 %d/%d，最高关键点置信 %.2f" % (hit, N, best))

sensor.stop()
MediaManager.deinit()
print("done")
