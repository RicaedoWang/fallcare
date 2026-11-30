# 用 RGB565 通道抓一张图，base64 分行走串口回传
import gc
import ubinascii
from media.sensor import *
from media.media import *

W, H = 640, 360

try:
    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
    sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
    MediaManager.init()
    sensor.run()
    img = None
    for i in range(60):
        img = sensor.snapshot(chn=CAM_CHN_ID_0)
    jpg = img.compress(quality=70)
    print("[jpg] %d bytes" % len(jpg))
    b = ubinascii.b2a_base64(jpg)
    try:
        s = b.decode()
    except Exception:
        s = str(b)
    s = s.replace("\r", "").replace("\n", "")
    print("[b64] %d chars" % len(s))
    for i in range(0, len(s), 100):
        print("B64:" + s[i:i + 100])
except Exception as e:
    print("[FATAL] %s: %s" % (type(e).__name__, e))
finally:
    try:
        sensor.stop()
    except Exception:
        pass
    try:
        MediaManager.deinit()
    except Exception:
        pass
    print("[done]")
