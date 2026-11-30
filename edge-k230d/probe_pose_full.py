"""probe_pose_full.py —— 带预热的姿态推理。

前几版命中 0 的两个原因，这一版都治好：
  1. AE 未收敛：skip_frames 是 NotImplementedError，必须先连拍几十帧把画面喂亮
  2. 人离镜头太近，只有头和肩，YOLO 不认「人」——这个得靠人退后

预处理仍是 640x360 -> ai2d -> 320x320（直接缩放）。
如果人退到全身入镜后还是 0 框，下一步才换官方 letterbox（pad+resize），
因为那时候「形变」才可能是真凶，现在还不能下这个结论。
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
WARM = 60
N = 30

sensor = Sensor(width=1280, height=960)
sensor.reset()
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_0)
MediaManager.init()
sensor.run()

# ---- 预热：AE 只能靠连续取帧推动 ----
t0 = time.ticks_ms()
for i in range(WARM):
    sensor.snapshot(chn=CAM_CHN_ID_0)
print("[warm] %d 帧 %d ms" % (WARM, time.ticks_ms() - t0))

kpu = nn.kpu()
kpu.load_kmodel("/sdcard/examples/kmodel/yolov8n-pose.kmodel")
ai2d = Ai2d(0)
ai2d.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                    np.uint8, np.uint8)
ai2d.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
ai2d.build([1, 3, H, W], [1, 3, MS, MS])
print("[ok] 就绪，跑 %d 帧" % N)

hit = 0
best = 0.0
for i in range(N):
    t1 = time.ticks_ms()
    img = sensor.snapshot(chn=CAM_CHN_ID_0)
    np_in = img.to_numpy_ref()
    tensor = ai2d.run(np_in)
    kpu.set_input_tensor(0, tensor)
    kpu.run()
    out = kpu.get_output_tensor(0).to_numpy()
    t2 = time.ticks_ms()

    res = aidemo.person_kp_postprocess(out, [H, W], [MS, MS], 0.2, 0.5)
    nb = len(res[0]) if res[0] else 0
    if nb > 0:
        hit += 1
        kps = res[1][0]
        confs = [kps[k][2] for k in range(min(17, len(kps)))]
        m = max(confs)
        if m > best:
            best = m
        print("帧%-2d %dms 框=%d 最高点=%.2f box=%s"
              % (i, t2 - t1, nb, m, res[0][0]))
    else:
        print("帧%-2d %dms 框=0" % (i, t2 - t1))
    gc.collect()

print("=" * 40)
print("命中 %d/%d，最高关键点置信 %.2f" % (hit, N, best))

sensor.stop()
MediaManager.deinit()
print("done")
