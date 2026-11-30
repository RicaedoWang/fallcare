# -*- coding: utf-8 -*-
"""probe_dirs.py —— T-813 探针 B：定位板内 AI 库与示例的真实路径。

为什么单独写这一个
------------------
上一轮 `mpremote connect COM3 exec "print(open('/sdcard/libs/AIBase.py').read())"`
抛了 OSError，mpremote 没走正常的 exit_raw_repl，板子被留在 raw REPL，
之后连纯串口 `print()` 都是零回显，只能物理 RESET 才救回来。

所以规矩改了：**凡是发给板子执行的代码，异常一律在脚本内吃掉**，
绝不让任何 Throwable 逃到 mpremote 的传输层。这个脚本每一处 IO 都包了
try/except，最坏情况也只是少打一行，不会把板子搞死。

只读，不写任何文件，不 import 任何会开硬件的模块。
"""

import os
import sys

TARGETS = (
    "/sdcard/libs",
    "/sdcard/examples/libs",
    "/sdcard/examples/utils",
    "/sdcard/examples/ai_test_utils",
    "/sdcard/examples/05-AI-Demo",
)


def dump(path, limit=60):
    try:
        names = os.listdir(path)
    except Exception as e:
        print("DIR %-32s ERR %s" % (path, e))
        return
    print("DIR %-32s n=%d" % (path, len(names)))
    shown = 0
    for name in names:
        if shown >= limit:
            print("    ... 还有 %d 项略" % (len(names) - shown))
            break
        full = path.rstrip("/") + "/" + name
        try:
            st = os.stat(full)
            size = st[6]
            head = st[0]
            kind = "d" if (head & 0x4000) else "f"
        except Exception:
            size = -1
            kind = "?"
        print("    %s %-36s %d" % (kind, name, size))
        shown += 1


def main():
    print("===PROBE-BEGIN===")
    print("VER=" + sys.version)
    print("CWD=" + os.getcwd())
    try:
        print("SYSPATH=" + str(sys.path))
    except Exception as e:
        print("SYSPATH ERR " + str(e))

    for target in TARGETS:
        dump(target)

    # 主循环用到的两个关键模块到底在哪，逐个试 import，但不初始化硬件
    for mod in ("libs.AIBase", "libs.PipeLine", "libs.AI2D", "libs.Utils", "aicube", "nncase_runtime"):
        try:
            __import__(mod)
            print("IMPORT %-20s OK" % mod)
        except Exception as e:
            print("IMPORT %-20s FAIL %s: %s" % (mod, type(e).__name__, e))

    print("===PROBE-END===")


try:
    main()
except Exception as outer:
    print("!! 外层异常: %s: %s" % (type(outer).__name__, outer))
