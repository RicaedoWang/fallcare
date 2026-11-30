"""probe_pipeline_data.py —— 验证「数据流是不是垃圾」，不看检测结果。

现象：25 帧姿态全 0 框，最高置信度 0.00。两种可能：
  A. 镜头前真没人
  B. ai2d 喂进 KPU 的 tensor 是空的/全黑 → 模型当然啥也看不见

区分办法：把每一段的数据都抓出来抽样看
  1. img.to_numpy_ref()   —— sensor 到底给没给像素
  2. ai2d.run() 的输出     —— 缩放有没有把图弄丢（用 kpu.get_input_tensor 读回）
  3. kpu 输出 tensor        —— 模型有没有在算

ulab 的 ndarray 没有 .min()/.max()，只能手动抽样遍历，别踩这个坑。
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


def probe(name, arr, n=600):
    """抽样看一段数据的量级。n 是抽样点数，够看出全 0 还是正常像素。"""
    try:
        total = len(arr)
    except Exception:
        print("  %s: 取不到长度 (%s)" % (name, type(arr)))
        return
    if total == 0:
        print("  %s: 长度 0" % name)
        return
    step = max(1, total // n)
    cnt = 0
    s = 0
    mx = 0
    mn = 999
    nz = 0
    i = 0
    while i < total and cnt < n:
        v = arr[i]
        s += v
        if v > mx:
            mx = v
        if v < mn:
            mn = v
        if v != 0:
            nz += 1
        cnt += 1
        i += step
    print("  %-14s 长度=%-8d 抽样%d点 均值=%.1f 最小=%d 最大=%d 非零占比=%.0f%%"
          % (name, total, cnt, s / cnt, mn, mx, nz * 100.0 / cnt))


sensor = Sensor(width=1280, height=960)
sensor.reset()
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_0)
MediaManager.init()
sensor.run()
print("[ok] 摄像头就绪")

kpu = nn.kpu()
kpu.load_kmodel("/sdcard/examples/kmodel/yolov8n-pose.kmodel")

ai2d = Ai2d(0)
ai2d.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                    np.uint8, np.uint8)
ai2d.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
ai2d.build([1, 3, H, W], [1, 3, MS, MS])

print("=== 第 1 帧数据流逐段检查 ===")
img = sensor.snapshot(chn=CAM_CHN_ID_0)
print("[1] sensor 图像: %dx%d format=%s" % (img.width(), img.height(), img.format()))
arr = img.to_numpy_ref()
probe("sensor像素", arr)

tensor = ai2d.run(arr)
kpu.set_input_tensor(0, tensor)

try:
    tin = kpu.get_input_tensor(0).to_numpy()
    probe("喂给KPU的输入", tin)
except Exception as e:
    print("  get_input_tensor 失败:", e)

kpu.run()
out = kpu.get_output_tensor(0).to_numpy()
print("[4] 输出 shape =", out.shape)
probe("模型输出", out)

res = aidemo.person_kp_postprocess(out, [H, W], [MS, MS], 0.2, 0.5)
print("[5] 后处理: 框数=%d" % (len(res[0]) if res[0] else 0))

# 再抓两帧，看像素是否在变（画面静止时可能真的没变化）
print("=== 连续 3 帧的像素均值（画面在动就该变）===")
for i in range(3):
    im = sensor.snapshot(chn=CAM_CHN_ID_0)
    a = im.to_numpy_ref()
    tot = len(a)
    step = max(1, tot // 400)
    s = 0
    c = 0
    j = 0
    while j < tot and c < 400:
        s += a[j]
        c += 1
        j += step
    print("  帧%d 均值=%.1f" % (i, s / c))
    time.sleep_ms(120)

sensor.stop()
MediaManager.deinit()
print("done")
