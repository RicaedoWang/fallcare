# -*- coding: utf-8 -*-
# =============================================================================
# probe_disp2.py —— 双通道 + 板载屏能不能共存？一步一步打标记，卡在哪一步一目了然
#
# 背景
# ----
# 已知两件事，各自都成立：
#   A) 单通道 640x360 RGB565 + Display + show_image  = 86 fps，正常（disp_test 实测）
#   B) 双通道(chn0 RGB565 + chn1 RGBP888) + 三模型，不开屏 = 3.9 fps，正常
# 但 A+B 合起来（ai_mix 开 DISP_ENABLE）→ 第一帧就没了，COM3 全静音，
# 后端 0 新帧。卡在 C 层，Ctrl-C 进不去。
#
# 这个探针只做一件事：把"双通道 + 屏"拆成 6 个带编号的步骤，每步都 print。
# 卡住时最后一条编号就是罪魁祸首，不用再猜。
#
# 看门狗
# ------
# 45 秒还没跑完就 machine.reset() 自己重启。这样即使又卡进 C 层，
# 板子也会自己活过来，不需要人按 RESET 键。
# =============================================================================
import gc
import time

import machine
import _thread

import image
from media.sensor import *
from media.media import *
from media.display import *
from machine import FPIOA, Pin

W, H = 640, 360
AI = 320            # chn1 直接出 320x320：缓冲只有 640x360 的 1/2.25，
                    # 少占 MMZ，还能省掉 ai2d 的 resize
DISP_H = 480
BL_PIN = 5
WATCHDOG_S = 45

# 探针正常跑完就把这个立起来，看门狗看到就自己退出。
# 不加这个，探针 10 秒跑完、看门狗 45 秒照样把板子重启，白跑。
_DONE = [False]


def watchdog():
    for _ in range(WATCHDOG_S * 10):
        if _DONE[0]:
            print("[WD] 探针已正常结束，看门狗撤销")
            return
        time.sleep(0.1)
    print("[WD] 超时 %.0fs，强制整板复位" % WATCHDOG_S)
    time.sleep(0.2)
    machine.reset()


def main():
    print("[P0] 探针启动")
    _thread.start_new_thread(watchdog, ())
    print("[P0] 看门狗 %ds" % WATCHDOG_S)

    print("[P1] mm free = %d KB" % (gc.mem_free() // 1024))

    fpioa = FPIOA()
    fpioa.set_function(BL_PIN, getattr(fpioa, "GPIO%d" % BL_PIN))
    bl = Pin(BL_PIN, Pin.OUT, pull=Pin.PULL_DOWN, drive=7)
    bl.value(1)

    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
    sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
    sensor.set_framesize(width=AI, height=AI, chn=CAM_CHN_ID_1)
    sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_1)
    print("[P2] 双通道已配置 chn0=%dx%d RGB565 / chn1=%dx%d RGBP888" % (W, H, AI, AI))

    Display.init(Display.ST7701, to_ide=False)
    print("[P3] Display.init ok %dx%d" % (Display.width(), Display.height()))

    try:
        MediaManager.init()
        print("[P4] MediaManager.init ok")
    except Exception as e:
        print("[P4] MediaManager.init 抛了（可忽略）：%s" % e)

    print("[P5] mm free before run = %d KB" % (gc.mem_free() // 1024))
    sensor.run()
    print("[P6] sensor.run ok")

    img = sensor.snapshot(chn=CAM_CHN_ID_0)
    print("[P7] chn0 snapshot ok %dx%d" % (img.width(), img.height()))

    ai = sensor.snapshot(chn=CAM_CHN_ID_1)
    print("[P8] chn1 snapshot ok %dx%d" % (ai.width(), ai.height()))

    Display.show_image(img, 0, (DISP_H - H) // 2)
    print("[P9] show_image ok")

    t0 = time.ticks_ms()
    n = 0
    while n < 60:
        img = sensor.snapshot(chn=CAM_CHN_ID_0)
        ai = sensor.snapshot(chn=CAM_CHN_ID_1)
        img.draw_string_advanced(10, 10, 32, "P%d" % n, color=(0, 0, 0),
                                 bg_color=(0, 220, 110))
        Display.show_image(img, 0, (DISP_H - H) // 2)
        n += 1
        if n % 20 == 0:
            el = time.ticks_ms() - t0
            print("[P10] %d 帧 / %d ms -> %.1f fps  mm=%dKB"
                  % (n, el, n * 1000.0 / el if el > 0 else 0, gc.mem_free() // 1024))
            gc.collect()

    print("[P11] 全部通过，双通道 + 屏可以共存")
    _DONE[0] = True


try:
    main()
except Exception as e:
    print("[FATAL] %s: %s" % (type(e).__name__, e))
    _DONE[0] = True
