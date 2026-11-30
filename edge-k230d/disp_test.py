# -*- coding: utf-8 -*-
# =============================================================================
# disp_test.py —— 单独验证「摄像头画面能不能上板载屏」，不碰推流不碰模型
#
# 为什么要单独一个脚本
# --------------------
# 上一次我直接 init 完 Display 就 show_image，板子当场卡死，Ctrl-C 都打不进去，
# 只能物理复位。根因：**show_image 必须在 sensor.run() 之后调**。
# Display 的 VO（video output）靠摄像头通道喂时钟，没有源它就一直等 vsync，
# 阻塞在 C 层，os.exitpoint() 根本检查不到。
#
# 所以这个脚本严格遵守官方 PipeLine 的顺序：
#     sensor.reset() -> Display.init() -> MediaManager.init() -> sensor.run()
#     -> 才开始 show_image
#
# 期望结果
# --------
#   屏上出现实时画面，左上角一块红条。屏幕 640x480，画面 640x360 居中。
#   打印的 fps 是"取帧 + 上屏"的合成帧率，纯显示不做推理，应该在 20 fps 以上。
#   如果只有 3~5 fps，说明瓶颈在别处（大概率是 show_image 的格式转换）。
# =============================================================================
import time

import image
from media.sensor import *
from media.media import *
from media.display import *
from machine import FPIOA, Pin

W, H = 640, 360          # 摄像头取流分辨率（跟主脚本一致）
DISP_H = 480             # ST7701 这块屏是 640x480
BL_PIN = 5               # 背光脚，原厂 main.py 用的就是 GPIO5
WARM = 50                # skip_frames 不可用，曝光只能靠连拍收敛
FRAMES = 90              # 跑多少帧后收工


def main():
    # 背光必须在 init 之前或紧跟着开，否则画面在跑、屏是黑的，很容易误判成"没输出"
    fpioa = FPIOA()
    # FPIOA 的常量不一定支持加法，用 getattr 拿真实的 GPIO5 枚举值
    fpioa.set_function(BL_PIN, getattr(fpioa, "GPIO%d" % BL_PIN))
    bl = Pin(BL_PIN, Pin.OUT, pull=Pin.PULL_DOWN, drive=7)
    bl.value(1)
    print("[ok] 背光 GPIO%d 已点亮" % BL_PIN)

    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
    sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
    print("[ok] sensor 通道配置完成 %dx%d RGB565" % (W, H))

    Display.init(Display.ST7701, to_ide=False)
    print("[ok] Display ST7701 %dx%d" % (Display.width(), Display.height()))

    MediaManager.init()
    sensor.run()
    print("[ok] sensor.run() —— 到这里 VO 才有源，下面才允许 show_image")

    for _ in range(WARM):
        sensor.snapshot(chn=CAM_CHN_ID_0)
    print("[ok] 预热 %d 帧" % WARM)

    t0 = time.ticks_ms()
    n = 0
    while n < FRAMES:
        img = sensor.snapshot(chn=CAM_CHN_ID_0)
        # 红条只是"这张图确实是当前帧"的证据，免得把屏上残留当实时
        img.draw_rectangle(16, 16, 260, 44, color=(255, 0, 0), fill=True)
        img.draw_string(24, 26, "LIVE %d" % n, color=(255, 255, 255), scale=2)
        Display.show_image(img, 0, (DISP_H - H) // 2)
        n += 1
        if n % 30 == 0:
            print("  已显示 %d 帧" % n)
    el = time.ticks_ms() - t0
    fps = n * 1000.0 / el if el > 0 else 0
    print("[done] %d 帧 / %d ms -> %.1f fps" % (n, el, fps))

    try:
        sensor.stop()
    except Exception:
        pass
    try:
        Display.deinit()
    except Exception:
        pass
    try:
        MediaManager.deinit()
    except Exception:
        pass
    print("[done] 资源已释放")


try:
    main()
except KeyboardInterrupt:
    print("[stop] 用户中断")
except Exception as e:
    print("[FATAL] %s: %s" % (type(e).__name__, e))
    try:
        Display.deinit()
    except Exception:
        pass
    try:
        MediaManager.deinit()
    except Exception:
        pass
