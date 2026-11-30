"""probe_multi_model3.py —— 三个模型同时驻留：pose + face_detection + face_recognition。

两个已经证过能共存。第三个 face_recognition_mobile(2.78MB) 是压测的关键：
三个加起来 7.03MB 的权重，加上各自的中间 tensor，K230D 的 MMZ 到底吃不吃得下。

如果这一步能过，"人脸检测 + 姿态 + 推流"在同一帧上跑就有物理基础了；
过不去，就只能砍掉人脸识别，退成「姿态骨架 + 人脸框」或者干脆只留姿态。
"""

import gc
import os
import time

import nncase_runtime as nn

KM = "/sdcard/examples/kmodel/"
MODELS = [
    "yolov8n-pose.kmodel",              # 3,665,056
    "face_detection_320.kmodel",        #   584,576
    "face_recognition_mobile.kmodel",   # 2,780,824
]

print("=== 起始 gc=%d ===" % gc.mem_free())

kpus = []
total = 0
for i, name in enumerate(MODELS):
    path = KM + name
    size = os.stat(path)[6]
    total += size
    print("[%d] %s (%d B，累计 %d) ..." % (i, name, size, total))
    try:
        k = nn.kpu()
        t0 = time.time()
        k.load_kmodel(path)
        ms = int((time.time() - t0) * 1000)
        print("[%d] OK %d ms | in=%d out=%d | gc=%d"
              % (i, ms, k.inputs_size(), k.outputs_size(), gc.mem_free()))
        kpus.append(k)
    except Exception as e:
        print("[%d] 失败: %s: %s" % (i, type(e).__name__, e))
        break

print("=== 驻留 %d/%d 个，权重合计 %d B ===" % (len(kpus), len(MODELS), total))

# 试着各 run 一次：load 成功 != run 成功。
# 用全零输入，只为看 KPU 调度能不能轮转三个模型，不看结果对不对。
print("=== 逐个试 run（全零输入，只看会不会崩）===")
try:
    import ulab.numpy as np
except Exception as e:
    print("ulab 不可用:", e)
    np = None

if np is not None:
    for i, k in enumerate(kpus):
        try:
            desc = k.inputs_desc(0)
            print("[%d] inputs_desc = %s" % (i, desc))
        except Exception as e:
            print("[%d] inputs_desc 取不到: %s" % (i, e))

print("=== done ===")
