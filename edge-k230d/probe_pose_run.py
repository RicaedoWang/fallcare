"""probe_pose_run.py —— 最小闭环：640x360 采图 → ai2d 缩到 320 → yolov8n-pose → 打印框数。

只跑 5 帧就退出，不做推流、不画图。目的是把三个最容易踩的坑一次性证掉：
  1. Sensor 的 RGB888P 常量到底叫什么
  2. ai2d 能不能把 640x360 直接 resize 到 320x320（不 pad）
  3. aidemo.person_kp_postprocess 的参数顺序和返回结构

如果这一步能打印出「框=N」，后面加画框和推流才有意义。
镜头前没人的话框会是 0——那不代表代码错，得有人站过去。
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

# 1) 先看清楚有哪些格式常量，别猜
#    实测：板子上的名字是 RGBP888（planar），不是 RGB888P。写反就是 AttributeError。
print("Sensor 里的格式常量:",
      [a for a in dir(Sensor) if ("RGB" in a or "GRAY" in a or "YUV" in a)])

sensor = None
try:
    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
    sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_0)
    MediaManager.init()
    sensor.run()
    print("[ok] 摄像头 %dx%d RGBP888 已启动" % (W, H))
except Exception as e:
    print("[FATAL] 摄像头: %s: %s" % (type(e).__name__, e))
    try:
        sensor = None
    except Exception:
        pass

if sensor is not None:
    print("[..] 加载 yolov8n-pose")
    kpu = nn.kpu()
    kpu.load_kmodel("/sdcard/examples/kmodel/yolov8n-pose.kmodel")
    print("[ok] load ok, in=%d out=%d" % (kpu.inputs_size(), kpu.outputs_size()))

    ai2d = Ai2d(0)
    ai2d.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                        np.uint8, np.uint8)
    ai2d.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
    ai2d.build([1, 3, H, W], [1, 3, MS, MS])
    print("[ok] ai2d %dx%d -> %dx%d" % (W, H, MS, MS))

    for i in range(5):
        t0 = time.time()
        img = sensor.snapshot(chn=CAM_CHN_ID_0)
        t1 = time.time()
        np_in = img.to_numpy_ref()
        t2 = time.time()
        tensor = ai2d.run(np_in)
        t3 = time.time()
        kpu.set_input_tensor(0, tensor)
        kpu.run()
        t4 = time.time()
        out = kpu.get_output_tensor(0).to_numpy()
        t5 = time.time()

        res = aidemo.person_kp_postprocess(out, [H, W], [MS, MS], 0.2, 0.5)

        n = len(res[0]) if res[0] else 0
        print("帧%d snap=%.0fms np=%.0fms ai2d=%.0fms kpu=%.0fms get=%.0fms | 框=%d"
              % (i, (t1 - t0) * 1000, (t2 - t1) * 1000, (t3 - t2) * 1000,
                 (t4 - t3) * 1000, (t5 - t4) * 1000, n))
        if n:
            for j in range(n):
                kp0 = res[1][j][0]
                print("    框[%d]=%s  关键点0=(%.1f,%.1f,s=%.2f)"
                      % (j, res[0][j], kp0[0], kp0[1], kp0[2]))
        gc.collect()

    try:
        sensor.stop()
        MediaManager.deinit()
        print("[ok] 摄像头已停")
    except Exception as e:
        print("[warn] 收尾: %s" % e)
    print("done")
