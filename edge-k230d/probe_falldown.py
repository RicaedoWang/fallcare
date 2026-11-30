# 验证 yolov5n-falldown 按官方参数能否出框
# 官方：输入 640x640、3 个输出头(stride 8/16/32)、anchors、labels=["Fall","NoFall"]
import gc
import time
import nncase_runtime as nn
import ulab.numpy as np
import aicube
from media.sensor import *
from media.media import *
from libs.AI2D import Ai2d

W, H = 640, 360
MW, MH = 640, 640
CONF = 0.3
NMS = 0.45
STRIDES = [8, 16, 32]
ANCHORS = [10, 13, 16, 30, 33, 23, 30, 61, 62, 45, 59, 119, 116, 90, 156, 198, 373, 326]
LABELS = ["Fall", "NoFall"]


def pad_param(src, dst):
    r = min(dst[0] / src[0], dst[1] / src[1])
    pad_w = (dst[0] - src[0] * r) / 2.0 / r
    pad_h = (dst[1] - src[1] * r) / 2.0 / r
    return int(pad_h), int(pad_h), int(pad_w), int(pad_w)


try:
    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
    sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_0)
    MediaManager.init()
    sensor.run()

    img = None
    for i in range(60):
        img = sensor.snapshot(chn=CAM_CHN_ID_0)
    print("[ok] 相机+预热完成 gc=%dKB" % (gc.mem_free() // 1024))

    kpu = nn.kpu()
    kpu.load_kmodel("/sdcard/examples/kmodel/yolov5n-falldown.kmodel")
    ai2d = Ai2d(0)
    ai2d.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                        np.uint8, np.uint8)
    top, bottom, left, right = pad_param([W, H], [MW, MH])
    print("[param] pad top=%d bottom=%d left=%d right=%d" % (top, bottom, left, right))
    ai2d.pad([0, 0, 0, 0, top, bottom, left, right], 0, [0, 0, 0])
    ai2d.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
    ai2d.build([1, 3, H, W], [1, 3, MH, MW])
    print("[ok] falldown 就绪 gc=%dKB" % (gc.mem_free() // 1024))

    # 先确认输出头形状
    np_in = img.to_numpy_ref()
    t = ai2d.run(np_in)
    kpu.set_input_tensor(0, t)
    kpu.run()
    for j in range(3):
        try:
            o = kpu.get_output_tensor(j).to_numpy()
            print("[out%d] shape=%s 元素数=%d" % (j, o.shape, o.size))
        except Exception as e:
            print("[out%d] 读取失败 %s" % (j, e))

    hit = 0
    for i in range(6):
        t0 = time.ticks_ms()
        im = sensor.snapshot(chn=CAM_CHN_ID_0)
        tt = ai2d.run(im.to_numpy_ref())
        kpu.set_input_tensor(0, tt)
        kpu.run()
        o0 = kpu.get_output_tensor(0).to_numpy()
        o1 = kpu.get_output_tensor(1).to_numpy()
        o2 = kpu.get_output_tensor(2).to_numpy()
        dets = aicube.anchorbasedet_post_process(o0, o1, o2, [MW, MH], [W, H],
                                                STRIDES, len(LABELS), CONF, NMS,
                                                ANCHORS, False)
        t1 = time.ticks_ms()
        nd = len(dets) if dets else 0
        if nd:
            hit += 1
        print("[f%d] %d框 %dms" % (i, nd, t1 - t0))
        if nd:
            for d in dets[:3]:
                cls = int(d[0])
                print("     -> %s score=%.3f xy=(%.0f,%.0f)-(%.0f,%.0f)"
                      % (LABELS[cls] if cls < len(LABELS) else cls, d[1],
                         d[2], d[3], d[4], d[5]))
        gc.collect()

    print("-" * 40)
    print("falldown 命中 %d/6" % hit)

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
