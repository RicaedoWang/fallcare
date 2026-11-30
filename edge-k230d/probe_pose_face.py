# 验证：同一帧上跑 pose + face_detection 两个模型
# 目的：确认两个 ai2d / 两个 kpu 实例互不干扰，且人脸检测能出框
import os
import gc
import time
import nncase_runtime as nn
import ulab.numpy as np
import aidemo
from media.sensor import *
from media.media import *
from libs.AI2D import Ai2d

W, H = 640, 360
MS = 320
CONF_P, NMS_P = 0.25, 0.45
CONF_F, NMS_F = 0.1, 0.3
SX = W / MS
SY = H / MS


def letterbox_pad_param(src, dst):
    """把 src 保持比例缩进 dst，返回原图空间的上下左右 padding。"""
    r = min(dst[0] / src[0], dst[1] / src[1])
    new_w = src[0] * r
    new_h = src[1] * r
    pad_w = (dst[0] - new_w) / 2.0 / r
    pad_h = (dst[1] - new_h) / 2.0 / r
    return int(pad_h), int(pad_h), int(pad_w), int(pad_w), r


def free_kb():
    return gc.mem_free() // 1024


def load_anchors(path, n, d):
    try:
        a = np.fromfile(path, dtype=np.float)
        return a.reshape((n, d))
    except Exception as e:
        print("[warn] np.fromfile 失败(%s)，改 frombuffer" % e)
        f = open(path, "rb")
        data = f.read()
        f.close()
        a = np.frombuffer(data, dtype=np.float)
        return a.reshape((n, d))


try:
    # ---------- 相机：双通道 ----------
    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
    sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_1)
    sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_1)
    MediaManager.init()
    sensor.run()
    print("[ok] 双通道 %dx%d 启动" % (W, H))

    for i in range(50):
        sensor.snapshot(chn=CAM_CHN_ID_0)
    print("[ok] 预热完成 gc=%dKB" % free_kb())

    # ---------- 模型 1：姿态 ----------
    kpu_p = nn.kpu()
    kpu_p.load_kmodel("/sdcard/examples/kmodel/yolov8n-pose.kmodel")
    ai2d_p = Ai2d(0)
    ai2d_p.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                          np.uint8, np.uint8)
    ai2d_p.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
    ai2d_p.build([1, 3, H, W], [1, 3, MS, MS])
    print("[ok] pose 就绪 gc=%dKB" % free_kb())

    # ---------- 模型 2：人脸检测 ----------
    kpu_f = nn.kpu()
    kpu_f.load_kmodel("/sdcard/examples/kmodel/face_detection_320.kmodel")
    ai2d_f = Ai2d(0)
    ai2d_f.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                          np.uint8, np.uint8)
    top, bottom, left, right, _ = letterbox_pad_param([W, H], [MS, MS])
    ai2d_f.pad([0, 0, 0, 0, top, bottom, left, right], 0, [104, 117, 123])
    ai2d_f.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
    ai2d_f.build([1, 3, H, W], [1, 3, MS, MS])
    anchors = load_anchors("/sdcard/examples/utils/prior_data_320.bin", 4200, 4)
    print("[ok] face_det 就绪 anchors=%s gc=%dKB" % (anchors.shape, free_kb()))

    # ---------- 逐帧 ----------
    n_face_hit = 0
    n_pose_hit = 0
    for i in range(6):
        t0 = time.ticks_ms()
        ai_img = sensor.snapshot(chn=CAM_CHN_ID_1)
        np_in = ai_img.to_numpy_ref()
        t1 = time.ticks_ms()

        # pose
        tp = ai2d_p.run(np_in)
        kpu_p.set_input_tensor(0, tp)
        kpu_p.run()
        out_p = kpu_p.get_output_tensor(0).to_numpy()
        res_p = aidemo.person_kp_postprocess(out_p, [MS, MS], [MS, MS], CONF_P, NMS_P)
        t2 = time.ticks_ms()
        np_box = len(res_p[0]) if res_p[0] else 0
        if np_box:
            n_pose_hit += 1

        # face detection
        tf = ai2d_f.run(np_in)
        kpu_f.set_input_tensor(0, tf)
        kpu_f.run()
        outs = [kpu_f.get_output_tensor(j).to_numpy() for j in range(9)]
        res_f = aidemo.face_det_post_process(CONF_F, NMS_F, MS, anchors, [W, H], outs)
        t3 = time.ticks_ms()

        if len(res_f) == 0:
            dets, landms = [], []
        else:
            dets, landms = res_f[0], res_f[1]
        nf = len(dets) if dets else 0
        if nf:
            n_face_hit += 1

        print("[f%d] pose=%d人 %dms | face=%d张 %dms | 总%dms"
              % (i, np_box, t2 - t1, nf, t3 - t2, t3 - t0))
        if np_box:
            b = res_p[0][0]
            print("     人体框 x1=%.0f y1=%.0f x2=%.0f y2=%.0f (模型空间, ×2/×1.125 后是画面坐标)"
                  % (b[0], b[1], b[2], b[3]))
        if nf:
            d = dets[0]
            print("     人脸框 x1=%.0f y1=%.0f w=%.0f h=%.0f score=%.3f  (画面 %dx%d)"
                  % (d[0], d[1], d[2], d[3], d[4] if len(d) > 4 else -1, W, H))
            lm = landms[0]
            xs = [lm[k * 2] for k in range(5)]
            ys = [lm[k * 2 + 1] for k in range(5)]
            print("     5点 x=%s" % [round(v, 1) for v in xs])
            print("     5点 y=%s" % [round(v, 1) for v in ys])
        gc.collect()

    print("-" * 44)
    print("姿态命中 %d/6，人脸命中 %d/6" % (n_pose_hit, n_face_hit))
    print("[end] gc=%dKB" % free_kb())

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
