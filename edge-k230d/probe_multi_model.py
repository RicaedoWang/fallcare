"""probe_multi_model.py —— 测两个 kmodel 能否同时驻留在一个 KPU 上。

为什么要测
----------
AIBase.py 表明 nn.kpu() 是「一实例一模型」：set_input_tensor(i, t) 的 i 是
输入索引，run() 不带参数。所以多模型不能靠一个 kpu 装，只能开多个实例。

但 BUG-025 已经证明这个 KPU 极不宽容：deinit 之后重建会永久阻塞，连大核
msh 一起拖死。多实例能不能共存，是全新问题，只能实测。

风险
----
如果卡死，板子会失去响应，必须物理断电。所以每一步都打点，卡在哪一步
一眼能看出来。

顺序设计
--------
先塞两个最可能要一起用的：pose(3.66MB) + face_detection(0.58MB) = 4.25MB。
过了再加 face_recognition(2.78MB) 到 7.03MB，看 MMZ 到底有多深。
"""

import gc
import os
import time

import nncase_runtime as nn

KM = "/sdcard/examples/kmodel/"

# 先只放两个。第三个单独一轮，见 probe_multi_model3.py
MODELS = [
    "yolov8n-pose.kmodel",
    "face_detection_320.kmodel",
]

print("=== 起始 gc.mem_free = %d ===" % gc.mem_free())

kpus = []
for i, name in enumerate(MODELS):
    print("[%d] 创建 kpu ..." % i)
    try:
        k = nn.kpu()
    except Exception as e:
        print("[%d] kpu() 失败: %s: %s" % (i, type(e).__name__, e))
        break

    path = KM + name
    size = os.stat(path)[6]
    print("[%d] load %s (%d B) ..." % (i, name, size))
    t0 = time.time()
    try:
        k.load_kmodel(path)
    except Exception as e:
        print("[%d] load 失败: %s: %s" % (i, type(e).__name__, e))
        break
    ms = int((time.time() - t0) * 1000)

    print("[%d] OK %d ms | in=%d out=%d | gc=%d"
          % (i, ms, k.inputs_size(), k.outputs_size(), gc.mem_free()))
    try:
        print("[%d] inputs_size=%s outputs_size=%s"
              % (i, k.inputs_size(), k.outputs_size()))
    except Exception:
        pass
    kpus.append(k)

print("=== 成功驻留 %d 个模型 ===" % len(kpus))
for i, k in enumerate(kpus):
    try:
        print("  [%d] %s in=%d out=%d" % (i, MODELS[i], k.inputs_size(), k.outputs_size()))
    except Exception as e:
        print("  [%d] 查询失败 %s" % (i, e))
print("=== 末尾 gc.mem_free = %d ===" % gc.mem_free())
print("=== done（不做 run，避免额外占用）===")
