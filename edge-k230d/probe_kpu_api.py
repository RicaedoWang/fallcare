"""probe_kpu_api.py —— 摸清 K230D 的 KPU 接口面，不加载任何模型。

上一版 `import nn` 直接 ImportError。CanMV K230 上正确的名字是
`nncase_runtime`（官方例程里 `import nncase_runtime as nn`），别按 PC 上的
nncase 习惯写。

为什么只敢看 dir()：
nn.kpu 一旦 deinit 再重建会死锁（BUG-025），锁死连大核 msh 都拖走，只能断电。
所以先把接口摸清，再决定怎么一次把三个模型塞进去。
"""

import gc
import os
import sys

print("--- 环境 ---")
print("sys.path =", sys.path)
for p in ("/sdcard/libs", "/sdcard/examples/05-AI-Demo"):
    try:
        names = os.listdir(p)
        print("%s 有 %d 项，前 8: %s" % (p, len(names), names[:8]))
    except Exception as e:
        print("%s 打不开: %s" % (p, e))

print("--- nncase_runtime ---")
try:
    import nncase_runtime as nn
    print("导入成功")
    print("模块属性:", [a for a in dir(nn) if not a.startswith("_")])
except Exception as e:
    print("失败:", type(e).__name__, e)
    nn = None

if nn is not None:
    try:
        kpu = nn.kpu()
        print("kpu 实例 OK")
        print("kpu 方法:", [a for a in dir(kpu) if not a.startswith("_")])
    except Exception as e:
        print("kpu() 失败:", type(e).__name__, e)

print("--- ulab.numpy ---")
try:
    import ulab.numpy as np
    print("ulab.numpy OK, 版本属性:", [a for a in dir(np) if a in ("array", "zeros", "float")])
except Exception as e:
    print("ulab.numpy 失败:", type(e).__name__, e)

print("--- 内存 ---")
print("gc.mem_free =", gc.mem_free())

print("--- 模型文件 ---")
for m in ("yolov8n-pose.kmodel", "face_detection_320.kmodel",
          "face_recognition_mobile.kmodel", "yolov5n-falldown.kmodel",
          "person_detect_yolov5n.kmodel", "face_landmark.kmodel"):
    p = "/sdcard/examples/kmodel/" + m
    try:
        print("  %-32s %9d B" % (m, os.stat(p)[6]))
    except Exception:
        print("  %-32s 不存在" % m)

print("--- done ---")
