"""probe_sensor.py —— 板端摄像头可用性探针（只读，不改任何文件）

目的：在写正式取流脚本之前，先确认三件事
  1. media.sensor 模块在不在，Sensor 类有没有预期的常量
  2. 摄像头能不能 reset + set_framesize，报什么错
  3. snapshot 出来的 Image 对象有没有 compress()（JPEG 编码能力）

不做的事：不初始化显示屏、不跑模型、不写 /sdcard。
"""

import sys

print("=== FallCare 摄像头探针 ===")
try:
    print("MicroPython", sys.implementation.version if hasattr(sys, "implementation") else "?")
except Exception:
    pass
print("sys.version", sys.version)

# --- 1. 模块与常量 ---
try:
    from media.sensor import Sensor, CAM_CHN_ID_0, CAM_CHN_ID_2
    print("[OK] media.sensor 导入成功")
except Exception as e:
    print("[FAIL] media.sensor:", e)
    Sensor = None

if Sensor is not None:
    # 注意：MicroPython 的 str.startswith 不接受 tuple，只能逐个前缀试
    chn = [a for a in dir(Sensor) if a.startswith("CAM_CHN")]
    pix = [a for a in dir(Sensor) if any(a.startswith(p) for p in ("RGB", "YUV", "GRAY"))]
    print("  通道常量:", chn)
    print("  像素格式:", pix)
    print("  方法:", [a for a in dir(Sensor) if not a.startswith("_")][:30])

# --- 2. 初始化摄像头 ---
sensor = None
if Sensor is not None:
    try:
        from media.media import MediaManager
        try:
            sensor = Sensor(width=1280, height=960)
            print("[OK] Sensor() 构造")
        except Exception as e:
            print("[WARN] Sensor(width,height) 失败:", e)
            sensor = Sensor()
            print("[OK] Sensor() 无参构造")
        sensor.reset()
        print("[OK] reset()")
        sensor.set_framesize(width=640, height=360, chn=CAM_CHN_ID_0)
        print("[OK] set_framesize 640x360 chn0")
        sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
        print("[OK] set_pixformat RGB565 chn0")
        MediaManager.init()
        print("[OK] MediaManager.init()")
        sensor.run()
        print("[OK] sensor.run()")
    except Exception as e:
        print("[FAIL] 初始化链路:", type(e).__name__, e)
        sensor = None

# --- 3. 抓一帧并尝试 JPEG 编码 ---
if sensor is not None:
    try:
        import time
        time.sleep(0.3)
        img = sensor.snapshot(chn=CAM_CHN_ID_0)
        print("[OK] snapshot ->", type(img).__name__)
        try:
            print("  size:", img.width(), "x", img.height(), "format:", img.format())
        except Exception:
            pass
        try:
            jpg = img.compress(quality=40)
            print("[OK] compress(q=40) ->", len(jpg), "字节, 头两字节:", jpg[:2])
            if jpg[:2] == b"\xff\xd8":
                print("  ✅ 是合法 JPEG（SOI 标记正确）")
            else:
                print("  ⚠ 不是标准 JPEG 头")
        except Exception as e:
            print("[FAIL] compress:", type(e).__name__, e)
    except Exception as e:
        print("[FAIL] snapshot:", type(e).__name__, e)
    finally:
        try:
            sensor.stop()
            print("[OK] sensor.stop()")
        except Exception:
            pass

print("=== 探针结束 ===")
