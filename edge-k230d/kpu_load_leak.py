# -*- coding: utf-8 -*-
"""kpu_load_leak.py —— 只测「反复 load_kmodel + 释放」是否泄漏，不碰摄像头。

为什么要单独做这个
------------------
BUG-025 的现象是：取帧 + 推理跑到 20~30 次之间板端停摆；而 falldown_fps2.py
每 10 帧 deinit + 重建，仍然断在**第 3 次** `kpu.load_kmodel()` 上。

两件事必须拆开：
  1. load/deinit 本身泄不泄漏（本脚本回答这个，不涉及 sensor）
  2. 推理过程泄不泄漏（要另跑带摄像头的脚本）

如果本脚本能连过 8 次，说明 `deinit()` 里的 `del self.kpu` + `nn.shrink_memory_pool()`
是有效的，第 3 次 load 失败是**前面的推理已经把 KPU 内存池吃光**，不是 load 本身的问题。

日志双写：stdout + /sdcard/load_test.txt（卡死时串口可能什么都吐不出来）
"""

import gc
import time
import nncase_runtime as nn

KMODEL = "/sdcard/examples/kmodel/yolov5n-falldown.kmodel"
ROUNDS = 8
LOG = "/sdcard/load_test.txt"


def log(s):
    print(s)
    try:
        with open(LOG, "a") as f:
            f.write(s + "\n")
    except Exception:
        pass


def main():
    try:
        with open(LOG, "w") as f:
            f.write("=== kpu load leak test ===\n")
    except Exception:
        pass

    log("model %s" % KMODEL)
    gc.collect()
    log("mem baseline %d" % gc.mem_free())

    ok = 0
    for i in range(ROUNDS):
        gc.collect()
        m0 = gc.mem_free()
        t0 = time.ticks_ms()
        try:
            k = nn.kpu()
            k.load_kmodel(KMODEL)
            dt = time.ticks_ms() - t0
            log("R%d load ok %d ms | pyheap %d -> %d" % (i, dt, m0, gc.mem_free()))
            ok += 1
        except Exception as e:
            log("R%d LOAD FAIL %s: %s" % (i, type(e).__name__, e))
            break

        # 与 AIBase.deinit() 相同的释放动作
        try:
            del k
            gc.collect()
            nn.shrink_memory_pool()
            time.sleep_ms(100)
            log("R%d released | pyheap %d" % (i, gc.mem_free()))
        except Exception as e:
            log("R%d RELEASE FAIL %s: %s" % (i, type(e).__name__, e))
            break

    log("=== RESULT ok=%d/%d ===" % (ok, ROUNDS))
    log("DONE")


try:
    main()
except Exception as exc:
    try:
        log("FATAL %s: %s" % (type(exc).__name__, exc))
    except Exception:
        pass
