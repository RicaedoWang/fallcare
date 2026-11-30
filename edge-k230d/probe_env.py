# -*- coding: utf-8 -*-
"""T-813 探针 A：板内环境（版本 / 内存 / 目录结构）
只读，不改任何东西。用 mpremote run 执行。
"""
import os
import gc
import sys

print("===PLATFORM===")
print("VER:" + sys.version)
print("PLAT:" + sys.platform)

gc.collect()
print("MEM_FREE:" + str(gc.mem_free()))
print("MEM_ALLOC:" + str(gc.mem_alloc()))

print("===DIRS===")
for p in ("/", "/sdcard", "/data", "/flash"):
    try:
        lst = os.listdir(p)
        print("DIR " + p + " n=" + str(len(lst)))
        for name in lst:
            print("   " + str(name))
    except Exception as e:
        print("DIR " + p + " ERR " + repr(e))

print("===DONE===")
