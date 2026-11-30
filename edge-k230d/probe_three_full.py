# 验证：yolov8n-pose + face_detection_320 + face_recognition(完整版46MB) 三模型能否共存
import os
import gc
import nncase_runtime as nn
import ulab.numpy as np

MODELS = [
    ("pose",       "/sdcard/examples/kmodel/yolov8n-pose.kmodel",            [1, 3, 320, 320]),
    ("face_det",   "/sdcard/examples/kmodel/face_detection_320.kmodel",      [1, 3, 320, 320]),
    ("face_rec",   "/sdcard/examples/kmodel/face_recognition.kmodel",        [1, 3, 112, 112]),
]


def free_kb():
    try:
        return gc.mem_free() // 1024
    except Exception:
        return -1


print("[start] gc_free=%d KB" % free_kb())
alive = []
for name, path, shape in MODELS:
    try:
        sz = os.stat(path)[6]
    except Exception:
        print("[skip] %-9s 文件不存在" % name)
        continue
    try:
        k = nn.kpu()
        k.load_kmodel(path)
        alive.append((name, k, shape))
        print("[ok]   %-9s %8.1f KB  已驻留 (%d 个)  gc=%d KB"
              % (name, sz / 1024.0, len(alive), free_kb()))
    except Exception as e:
        print("[FAIL] %-9s %s: %s" % (name, type(e).__name__, e))

print("--- 驻留清单 ---")
for name, k, shape in alive:
    print("  %-9s in_shape=%s" % (name, shape))

# 只用一个小模型验证推理通路没被 46MB 模型搞坏
if alive:
    name, k, shape = alive[0]
    try:
        n = shape[1] * shape[2] * shape[3]
        data = np.zeros((n,), dtype=np.uint8)
        t = nn.from_numpy(data.reshape(shape))
        k.set_input_tensor(0, t)
        k.run()
        out = k.get_output_tensor(0).to_numpy()
        print("[run] %s 输出 shape=%s 前3值=%s" % (name, out.shape, out.reshape(-1)[:3]))
    except Exception as e:
        print("[run] %s 推理失败 %s: %s" % (name, type(e).__name__, e))

print("[end] 存活模型数=%d  gc_free=%d KB" % (len(alive), free_kb()))
