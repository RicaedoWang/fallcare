"""probe_diag.py —— 一次问三个问题：
  1) Sensor 到底有哪些 RGB 像素格式常量（别猜名字）
  2) 官方 person_keypoint_detect.py 用的是哪个格式、怎么初始化
  3) 用 RGB565（推流验证过的格式）存一张图 -> base64 吐出来，确认镜头前有没有人
"""

import ubinascii
from media.sensor import *
from media.media import *

print("=== 1) Sensor 里的格式常量 ===")
for a in dir(Sensor):
    if not a.startswith("_"):
        v = getattr(Sensor, a)
        if isinstance(v, int) and ("RGB" in a or "YUV" in a or "GRAY" in a):
            print("   %-16s = %d" % (a, v))

print("=== 2) 官方例程 0-77 行 ===")
try:
    lines = open("/sdcard/examples/05-AI-Demo/person_keypoint_detect.py").readlines()
    for i in range(min(78, len(lines))):
        print("%3d|%s" % (i, lines[i].rstrip()[:150]))
except Exception as e:
    print("   读取失败:", type(e).__name__, e)

print("=== 3) RGB565 抓图 ===")
W, H = 640, 360
sensor = Sensor(width=1280, height=960)
sensor.reset()
sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
MediaManager.init()
sensor.run()
sensor.snapshot(chn=CAM_CHN_ID_0)
img = sensor.snapshot(chn=CAM_CHN_ID_0)
print("   img 尺寸 =", img.width(), "x", img.height())
jpg = img.compress(quality=45)
print("[jpg] %d B" % len(jpg))
b64 = ubinascii.b2a_base64(jpg).decode().replace("\n", "")
print("[b64] %d chars" % len(b64))
for i in range(0, len(b64), 100):
    print("B64:" + b64[i:i + 100])
print("END")

sensor.stop()
MediaManager.deinit()
