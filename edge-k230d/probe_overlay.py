"""probe_overlay.py —— 验证 RGBP888 帧上「画框」和「压 JPEG」能不能用。

为什么要单独验：
  推流脚本用的是 RGB565（draw + compress 都验证过），
  但推理必须喂 RGBP888（3 平面，KPU 要的就是它）。
  如果 RGBP888 也能 draw_line / draw_circle / compress，那就可以单通道搞定：
      拍一帧 RGBP888 -> ai2d 缩 320x320 -> 推理 -> 把框画回同一张 640x360 -> 压 JPEG -> UART
  省掉双通道和坐标系换算，代码量少一半。

  如果不能，就退回双通道：chn0 RGB565 显示用，chn1 RGBP888 推理用。

这一版先画几条线和一个圆在原地，看图里有没有出现，就知道 draw 支不支持。
"""

import ubinascii
import time
from media.sensor import *
from media.media import *

W, H = 640, 360
WARM = 60

sensor = Sensor(width=1280, height=960)
sensor.reset()
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_0)
MediaManager.init()
sensor.run()

for i in range(WARM):
    sensor.snapshot(chn=CAM_CHN_ID_0)

img = sensor.snapshot(chn=CAM_CHN_ID_0)
print("[ok] 帧已取")

# 画一个醒目的框 + 十字 + 圆，位置固定，方便肉眼核对
draw_ok = True
try:
    img.draw_rectangle(160, 60, 320, 240, color=(255, 0, 0), thickness=4)
    img.draw_circle(320, 120, 40, color=(0, 255, 0), thickness=4)
    img.draw_line(0, 0, 639, 359, color=(0, 0, 255), thickness=3)
    print("[ok] draw 调用未抛异常")
except Exception as e:
    draw_ok = False
    print("[FAIL] draw:", type(e).__name__, e)

# 再取一帧原图做对照（画之前的），两帧都吐出去比较
base = sensor.snapshot(chn=CAM_CHN_ID_0)
for tag, im in (("BASE", base), ("DRAW", img)):
    try:
        jpg = im.compress(quality=65)
        print("[%s] jpg %d B" % (tag, len(jpg)))
        b64 = ubinascii.b2a_base64(jpg).decode().replace("\n", "")
        for i in range(0, len(b64), 100):
            print("%s:%s" % (tag, b64[i:i + 100]))
    except Exception as e:
        print("[%s] compress 失败: %s %s" % (tag, type(e).__name__, e))

print("END")
sensor.stop()
MediaManager.deinit()
print("done")
