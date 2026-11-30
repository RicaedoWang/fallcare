"""probe_dump2.py —— 按 cam_stream 的做法：skip_frames 等曝光收敛后再拍。

上一版只 snapshot 两次就拍，画面接近全黑——不是没对准，是自动曝光还没跑稳。
这次 RGB565 + skip_frames(15)，q60，base64 吐出，看清镜头前到底是谁。
"""

import ubinascii
from media.sensor import *
from media.media import *

W, H = 640, 360

sensor = Sensor(width=1280, height=960)
sensor.reset()
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
MediaManager.init()
sensor.run()
try:
    sensor.skip_frames(15)
    print("[ok] skip_frames(15)")
except Exception as e:
    print("[warn] skip_frames:", type(e).__name__, e)

img = sensor.snapshot(chn=CAM_CHN_ID_0)
print("   img = %dx%d" % (img.width(), img.height()))
jpg = img.compress(quality=60)
print("[jpg] %d B" % len(jpg))
b64 = ubinascii.b2a_base64(jpg).decode().replace("\n", "")
print("[b64] %d chars" % len(b64))
for i in range(0, len(b64), 100):
    print("B64:" + b64[i:i + 100])
print("END")

sensor.stop()
MediaManager.deinit()
print("done")
