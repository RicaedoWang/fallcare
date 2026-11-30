# probe_face_smoke.py —— 不碰摄像头、不需要真人，纯验证 face_recognition 模型：
#   1) 能否从 05-AI-Demo 直接 import 官方类（绕开 PipeLine）
#   2) 46MB 完整版 kmodel 加载耗时 / Python 堆变化
#   3) 112x112 特征推理单帧耗时 + 输出维度
# 输入用全黑图，只关心"能不能跑通、跑多快"，不关心识别结果对不对。
import sys
import gc
import time
import ulab.numpy as np

sys.path.append("/sdcard/examples/05-AI-Demo")

W, H = 640, 360
MR = 112

t0 = time.ticks_ms()
from face_recognition import FaceDetApp, FaceRegistrationApp
print("[ok] import %.0f ms mem=%dKB" % (time.ticks_ms() - t0, gc.mem_free() // 1024))

KM_REG = "/sdcard/examples/kmodel/face_recognition.kmodel"

t0 = time.ticks_ms()
reg = FaceRegistrationApp(KM_REG, model_input_size=[MR, MR],
                          rgb888p_size=[W, H], display_size=[W, H])
print("[ok] load 完整版46MB %.0f ms mem=%dKB"
      % (time.ticks_ms() - t0, gc.mem_free() // 1024))

# 假的 5 点（左眼 右眼 鼻 左嘴 右嘴，画面空间 640x360）
landm = [200.0, 120.0, 440.0, 120.0, 320.0, 190.0, 240.0, 260.0, 400.0, 260.0]

t0 = time.ticks_ms()
reg.config_preprocess(landm)
print("[ok] affine 配置 %.0f ms" % (time.ticks_ms() - t0))

np_in = np.zeros((1, 3, H, W), dtype=np.uint8)

# 先热一次，再量三次：首次含 KPU 预热，单看首次会高估
t0 = time.ticks_ms()
feat = reg.run(np_in)
print("[hot] 首次 %.0f ms" % (time.ticks_ms() - t0))

for k in range(3):
    t0 = time.ticks_ms()
    feat = reg.run(np_in)
    print("[hot] 第%d次 %.0f ms" % (k + 1, time.ticks_ms() - t0))

print("[feat] type=%s" % type(feat))
try:
    print("[feat] shape=%s len=%d" % (feat.shape, len(feat)))
except Exception as e:
    print("[feat] len=%d (shape 不可用: %s)" % (len(feat), e))
try:
    print("[feat] 前6值=%s" % list(feat[:6]))
except Exception as e:
    print("[feat] 取值失败: %s" % e)

# 128 维特征的 norm 是不是 1（官方的 database_search 会再做一次归一化）
try:
    print("[feat] norm=%.6f" % float(np.linalg.norm(feat)))
except Exception as e:
    print("[feat] norm 算不了: %s" % e)

print("[done] mem=%dKB" % (gc.mem_free() // 1024))
