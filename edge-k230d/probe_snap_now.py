# probe_snap_now.py —— 抓一帧看画面到底有没有内容，别再用"检测不到脸"瞎猜
# 输出：/sdcard/_snap0.jpg（chn0 上屏那路）+ 像素统计
import sys
sys.path.append("/sdcard/examples/05-AI-Demo")

import gc
import ulab.numpy as np
from media.sensor import *
from media.media import *
from media.display import *
from machine import FPIOA, Pin

W, H = 640, 360
BL_PIN = 5

sensor = Sensor(width=1280, height=960)
sensor.reset()
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_1)
sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_1)

try:
    Display.init(Display.ST7701, to_ide=False)
    fpioa = FPIOA()
    fpioa.set_function(BL_PIN, getattr(fpioa, "GPIO%d" % BL_PIN))
    Pin(BL_PIN, Pin.OUT, pull=Pin.PULL_DOWN, drive=7).value(1)
    print("[ok] 屏已开")
except Exception as e:
    print("[warn] 屏: %s" % e)

try:
    MediaManager.init()
except Exception as e:
    print("[info] MediaManager: %s" % e)
sensor.run()

for i in range(60):
    sensor.snapshot(chn=CAM_CHN_ID_0)

img = sensor.snapshot(chn=CAM_CHN_ID_0)
print("[chn0] %dx%d fmt" % (img.width(), img.height()))
try:
    st = img.get_statistics()
    print("[chn0] mean=%s  min=%s  max=%s"
          % (st.mean(), st.min(), st.max()))
except Exception as e:
    print("[chn0] 统计失败: %s" % e)
try:
    img.save("/sdcard/_snap0.jpg")
    print("[ok] 存 /sdcard/_snap0.jpg")
except Exception as e:
    print("[warn] 存图失败: %s" % e)

ai = sensor.snapshot(chn=CAM_CHN_ID_1)
print("[chn1] %dx%d" % (ai.width(), ai.height()))
try:
    import os
    print("[chn1] stat ok")
except Exception:
    pass

# chn1 的 RGBP888 不能直接存 jpg，转一下
try:
    r = ai.to_rgb888()
    r.save("/sdcard/_snap1.jpg")
    print("[ok] 存 /sdcard/_snap1.jpg")
except Exception as e:
    print("[warn] chn1 存图失败: %s" % e)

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
print("[done]")
