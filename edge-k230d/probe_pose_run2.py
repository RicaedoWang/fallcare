"""probe_pose_run2.py —— 跑 25 帧姿态，把「没人」和「模型没输出」区分开。

上一版的问题：框=0，但分不清是镜头前真没人，还是推理输出是垃圾。
这一版补两件事：
  1. 用 ticks_ms 计时（time.time() 在这个固件上精度不够，全是 0ms）
  2. 不管有没有框，都把输出 tensor 的形状和数值范围打出来
     —— 如果 tensor 全 0 或者全是 NaN，那是 ai2d 喂错了；
        如果 tensor 有正常数值但框=0，那就是镜头前没人。

人站在镜头前跑这个，框数应该 > 0。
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
N = 25

sensor = Sensor(width=1280, height=960)
sensor.reset()
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_0)
MediaManager.init()
sensor.run()
print("[ok] 摄像头 %dx%d RGBP888" % (W, H))

kpu = nn.kpu()
kpu.load_kmodel("/sdcard/examples/kmodel/yolov8n-pose.kmodel")

ai2d = Ai2d(0)
ai2d.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                    np.uint8, np.uint8)
ai2d.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
ai2d.build([1, 3, H, W], [1, 3, MS, MS])
print("[ok] 就绪，跑 %d 帧" % N)

hit = 0
max_conf = 0.0
for i in range(N):
    t0 = time.ticks_ms()
    img = sensor.snapshot(chn=CAM_CHN_ID_0)
    np_in = img.to_numpy_ref()
    t1 = time.ticks_ms()
    tensor = ai2d.run(np_in)
    kpu.set_input_tensor(0, tensor)
    kpu.run()
    out = kpu.get_output_tensor(0).to_numpy()
    t2 = time.ticks_ms()

    res = aidemo.person_kp_postprocess(out, [H, W], [MS, MS], 0.2, 0.5)
    n = len(res[0]) if res[0] else 0

    if i == 0:
        # 只在第一帧看原始输出，确认不是全 0 / NaN
        try:
            flat = out.reshape(-1)
            print("  输出 shape=%s 元素=%d 最小=%.4f 最大=%.4f"
                  % (out.shape, flat.shape[0], flat.min(), flat.max()))
        except Exception as e:
            print("  输出探查失败:", e)

    if n > 0:
        hit += 1
        # res[1][j] 是 19 行 x3 列（17 关键点 + 2 个附加），第 3 列是置信度
        kps = res[1][0]
        s = [kps[k][2] for k in range(17)]
        conf = max(s)
        if conf > max_conf:
            max_conf = conf
        print("帧%-2d %.0fms 框=%d 最高点置信=%.2f 框坐标=%s"
              % (i, t2 - t1, n, conf, res[0][0]))
    else:
        print("帧%-2d %.0fms 框=0" % (i, t2 - t1))

    gc.collect()

print("=" * 40)
print("命中 %d/%d 帧，最高关键点置信度 %.2f" % (hit, N, max_conf))
print("如果命中=0 且输出最大值为 0 → 是 ai2d 喂错了，不是没人")
print("如果命中=0 但输出有正常数值 → 镜头前没人（或置信度低于 0.2）")

sensor.stop()
MediaManager.deinit()
print("done")
