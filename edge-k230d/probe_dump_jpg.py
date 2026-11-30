"""probe_dump_jpg.py —— 把一帧 640x360 画面压成 q40 JPEG，base64 分行吐到串口。

mpremote fs get 在这台机器上静默失败，所以走最原始的通道：
板子侧 base64 编码 -> 每行 100 字符 print -> PC 侧拼回来解码。
q40 下画面约 10KB，base64 约 14KB，115200 波特率几秒钟就吐完。
"""

import ubinascii
from media.sensor import *
from media.media import *

W, H = 640, 360

sensor = Sensor(width=1280, height=960)
sensor.reset()
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_0)
MediaManager.init()
sensor.run()

# 连拍两张，丢掉第一张（曝光未收敛）
sensor.snapshot(chn=CAM_CHN_ID_0)
img = sensor.snapshot(chn=CAM_CHN_ID_0)
jpg = img.compress(quality=45)
print("[jpg] %d B" % len(jpg))

b64 = ubinascii.b2a_base64(jpg).decode().replace("\n", "")
print("[b64] %d chars" % len(b64))
CH = 100
for i in range(0, len(b64), CH):
    print("B64:" + b64[i:i + CH])
print("END")

sensor.stop()
MediaManager.deinit()
