"""probe_dump3.py —— 连拍 100 帧等 AE 收敛，再存图。

为什么不能只拍两三张：
  sensor.skip_frames() 在这个固件上抛 NotImplementedError，
  所以"丢几帧等曝光"从来没生效过。AE 只能靠连续 snapshot 推动，
  只拍 2 张的话画面还是黑的（前两版就是这么黑掉的）。
  推流脚本能出正常画面，是因为它一秒钟拍几十张，几秒后自然就亮了。
"""

import ubinascii
import time
from media.sensor import *
from media.media import *

W, H = 640, 360
WARM = 100

sensor = Sensor(width=1280, height=960)
sensor.reset()
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
MediaManager.init()
sensor.run()

t0 = time.ticks_ms()
for i in range(WARM):
    sensor.snapshot(chn=CAM_CHN_ID_0)
print("[warm] 连拍 %d 帧，耗时 %d ms" % (WARM, time.ticks_ms() - t0))

img = sensor.snapshot(chn=CAM_CHN_ID_0)
jpg = img.compress(quality=70)
print("[jpg] %d B" % len(jpg))
b64 = ubinascii.b2a_base64(jpg).decode().replace("\n", "")
print("[b64] %d chars" % len(b64))
for i in range(0, len(b64), 100):
    print("B64:" + b64[i:i + 100])
print("END")

sensor.stop()
MediaManager.deinit()
print("done")
