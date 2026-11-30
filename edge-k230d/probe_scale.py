"""probe_scale.py —— 把坐标系钉死。

现象：框和骨架都画出来了，但整体偏向左侧，套不到人身上。
说明 person_kp_postprocess 的第二三个参数不是我想的 [宽,高]，
它内部的缩放规则得实测确认，不能猜。

这版的策略是「不给它机会自己缩」：
  直接把两个尺寸都传 [MS, MS] = [320, 320]，
  那么返回的坐标理论上就落在模型输入空间（320x320），
  再由我自己按 x*2.0 / y*1.125 换回 640x360 —— 缩放比完全可控。

同帧里画框 + 存图，图里对不对一眼就能看出来。
"""

import ubinascii
import gc

import nncase_runtime as nn
import ulab.numpy as np
from media.sensor import *
from media.media import *
from libs.AI2D import Ai2d
import aidemo

W, H = 640, 360
MS = 320
WARM = 50
SX = W / MS          # 2.0
SY = H / MS          # 1.125

sensor = Sensor(width=1280, height=960)
sensor.reset()
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_1)
sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_1)
MediaManager.init()
sensor.run()
for i in range(WARM):
    sensor.snapshot(chn=CAM_CHN_ID_0)
print("[ok] 预热完成，SX=%.3f SY=%.3f" % (SX, SY))

kpu = nn.kpu()
kpu.load_kmodel("/sdcard/examples/kmodel/yolov8n-pose.kmodel")
ai2d = Ai2d(0)
ai2d.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                    np.uint8, np.uint8)
ai2d.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
ai2d.build([1, 3, H, W], [1, 3, MS, MS])

img = sensor.snapshot(chn=CAM_CHN_ID_0)
ai = sensor.snapshot(chn=CAM_CHN_ID_1)
tensor = ai2d.run(ai.to_numpy_ref())
kpu.set_input_tensor(0, tensor)
kpu.run()
out = kpu.get_output_tensor(0).to_numpy()

# 关键：两个尺寸都传模型尺寸，让返回坐标留在 320x320 空间
res = aidemo.person_kp_postprocess(out, [MS, MS], [MS, MS], 0.25, 0.45)
nb = len(res[0]) if res[0] else 0
print("[box] 人数 =", nb)
if nb:
    b = res[0][0]
    print("[box] 原始 =", b)
    print("[box] 换算后 =", [int(b[0] * SX), int(b[1] * SY),
                            int(b[2] * SX), int(b[3] * SY)])
    kps = res[1][0]
    for k in range(17):
        v = kps[k]
        print("  kp%-2d 模型(%7.2f,%7.2f) s=%.2f -> 画面(%4d,%4d)"
              % (k, v[0], v[1], v[2], int(v[0] * SX), int(v[1] * SY)))

    # 用换算后的坐标画，验证对不对
    x1, y1 = int(b[0] * SX), int(b[1] * SY)
    x2, y2 = int(b[2] * SX), int(b[3] * SY)
    try:
        img.draw_rectangle(x1, y1, x2 - x1, y2 - y1, color=(0, 255, 0), thickness=3)
    except Exception as e:
        print("!! 画框失败", e)
    SK = [(5, 6), (5, 7), (7, 9), (6, 8), (8, 10), (5, 11), (6, 12),
          (11, 12), (11, 13), (13, 15), (12, 14), (14, 16),
          (0, 1), (0, 2), (1, 3), (2, 4)]
    for a, c in SK:
        if kps[a][2] >= 0.5 and kps[c][2] >= 0.5:
            try:
                img.draw_line(int(kps[a][0] * SX), int(kps[a][1] * SY),
                              int(kps[c][0] * SX), int(kps[c][1] * SY),
                              color=(255, 64, 0), thickness=3)
            except Exception:
                pass
    for k in range(17):
        if kps[k][2] >= 0.5:
            try:
                img.draw_circle(int(kps[k][0] * SX), int(kps[k][1] * SY), 4,
                                color=(255, 0, 255), thickness=2)
            except Exception:
                pass

gc.collect()
jpg = img.compress(quality=35)
print("[jpg] %d B" % len(jpg))
b64 = ubinascii.b2a_base64(jpg).decode().replace("\n", "")
for i in range(0, len(b64), 100):
    print("B64:" + b64[i:i + 100])
print("END")

sensor.stop()
MediaManager.deinit()
print("done")
