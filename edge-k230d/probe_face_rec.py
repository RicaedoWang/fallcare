# -*- coding: utf-8 -*-
# =============================================================================
# probe_face_rec.py —— 人脸识别全链路验证（摄像头实时）
#
# 验证四件事：
#   1) face_det_post_process 回传的 5 个五官点（rf[1]）在 640x360 下的真实形状/数值
#      —— ai_mix.py 里一直只用了 rf[0]（框），五官点拿到了但从没打印过
#   2) 检测 -> 五官点 affine -> 512 维特征 这条链在实时流里稳不稳
#   3) 加载 /sdcard/face_db/ 的库并做比对，打印 score（库空时全是 unknown）
#   4) 每步耗时，用来算接进 ai_mix.py 之后掉多少帧
#
# 库的命名约定：<name>__<i>.bin（face_reg.py 产出），解析时按 "__" 右切一次。
# =============================================================================
import sys

# 顺序有讲究：media.sensor / media.media 是 star import，会把 sys 这个名字
# 覆盖成它们模块里的 sys（实测 "module object has no attribute 'path'"）。
# 所以 append 必须放在所有 "from xx import *" 之前，之后一律不再碰 sys。
sys.path.append("/sdcard/examples/05-AI-Demo")

import os
import gc
import time

import ulab.numpy as np
from media.sensor import *
from media.media import *
from face_recognition import FaceDetApp, FaceRegistrationApp

# ============================ 配置 ============================
W, H = 640, 360
MP, MR = 320, 112

DB_DIR = "/sdcard/face_db/"
KM_FACE = "/sdcard/examples/kmodel/face_detection_320.kmodel"
KM_REG = "/sdcard/examples/kmodel/face_recognition.kmodel"
FACE_ANCHOR_FILE = "/sdcard/examples/utils/prior_data_320.bin"

CONF_FACE, NMS_FACE = 0.35, 0.30   # 跟 ai_mix.py 一致
MATCH_THRESH = 0.75                # 官方值，先用它，实测后再谈调不调
REC_EVERY = 5                      # 每 N 帧做一次识别（真实接入时也要降频）
MAX_FRAMES = 300

WARM = 40

_SENSOR = None


def db_load():
    """读库。返回 (names, feats)，feats 已预归一化——比对时不用再算一遍 norm。"""
    names = []
    feats = []
    try:
        fns = os.listdir(DB_DIR)
    except Exception as e:
        print("[db] 目录读不了: %s" % e)
        return names, feats
    for fn in fns:
        if not fn.endswith(".bin"):
            continue
        try:
            fh = open(DB_DIR + fn, "rb")
            data = fh.read()
            fh.close()
        except Exception as e:
            print("[db] 读 %s 失败: %s" % (fn, e))
            continue
        fv = np.frombuffer(data, dtype=np.float)
        if len(fv) != 512:
            print("[db] 跳过 %s：维度 %d != 512" % (fn, len(fv)))
            continue
        nrm = np.linalg.norm(fv)
        if nrm <= 0:
            print("[db] 跳过 %s：norm=0" % fn)
            continue
        feats.append(fv / nrm)
        # laowang__0.bin -> laowang
        names.append(fn[:-4].rsplit("__", 1)[0])
    print("[db] 载入 %d 条特征，涉及 %s" % (len(feats), sorted(set(names))))
    return names, feats


def db_search(fv, names, feats):
    """余弦相似度映射到 [0,1]：score = cos/2 + 0.5。这是官方 database_search 的算法。"""
    if not feats:
        return "unknown", 0.0
    nrm = np.linalg.norm(fv)
    if nrm <= 0:
        return "unknown", 0.0
    q = fv / nrm
    best = 0.0
    bi = -1
    for i in range(len(feats)):
        s = float(np.dot(q, feats[i])) / 2.0 + 0.5
        if s > best:
            best = s
            bi = i
    if bi < 0 or best < MATCH_THRESH:
        return "unknown", best
    return names[bi], best


def main():
    global _SENSOR

    names, feats = db_load()

    sensor = Sensor(width=1280, height=960)
    _SENSOR = sensor
    sensor.reset()
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_1)
    sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_1)
    try:
        MediaManager.init()
    except Exception as e:
        print("[info] MediaManager.init: %s" % e)
    sensor.run()
    print("[ok] 相机 chn1 %dx%d RGBP888" % (W, H))

    for i in range(WARM):
        sensor.snapshot(chn=CAM_CHN_ID_1)
    print("[ok] 预热 %d 帧 gc=%dKB" % (WARM, gc.mem_free() // 1024))

    t0 = time.ticks_ms()
    det = FaceDetApp(KM_FACE, model_input_size=[MP, MP],
                     anchors=np.fromfile(FACE_ANCHOR_FILE, dtype=np.float).reshape((4200, 4)),
                     confidence_threshold=CONF_FACE, nms_threshold=NMS_FACE,
                     rgb888p_size=[W, H], display_size=[W, H])
    det.config_preprocess()
    print("[ok] face_det 就绪 %.0f ms" % (time.ticks_ms() - t0))

    t0 = time.ticks_ms()
    reg = FaceRegistrationApp(KM_REG, model_input_size=[MR, MR],
                              rgb888p_size=[W, H], display_size=[W, H])
    print("[ok] face_rec 就绪 %.0f ms gc=%dKB"
          % (time.ticks_ms() - t0, gc.mem_free() // 1024))

    print("-" * 50)
    print("站到镜头前，正脸。跑 %d 帧自动收工。" % MAX_FRAMES)
    print("-" * 50)

    frames = 0
    det_ms = 0
    reg_ms = 0
    hit = 0
    miss = 0
    first_landm = True

    while frames < MAX_FRAMES:
        try:
            os.exitpoint()
        except KeyboardInterrupt:
            raise
        except Exception:
            pass

        np_in = sensor.snapshot(chn=CAM_CHN_ID_1).to_numpy_ref()
        frames += 1

        if frames % REC_EVERY != 0:
            gc.collect()
            continue

        t_a = time.ticks_ms()
        boxes, landms = det.run(np_in)
        det_ms = time.ticks_ms() - t_a
        n = len(boxes) if boxes else 0

        if n == 0:
            print("[%d] 无脸  det=%.0fms" % (frames, det_ms))
        else:
            # 五官点的真实形状只打一次，够看清就够了
            if first_landm:
                first_landm = False
                print("[shape] dets=%d  type(landms)=%s  len=%d"
                      % (n, type(landms).__name__, len(landms)))
                try:
                    lm = landms[0]
                    print("[shape] landm len=%d  shape=%s"
                          % (len(lm), lm.shape if hasattr(lm, "shape") else "n/a"))
                    print("[shape] landm 值=%s" % [round(float(v), 1) for v in lm])
                except Exception as e:
                    print("[shape] 读 landm 出错: %s" % e)
                try:
                    b = boxes[0]
                    print("[shape] box=%s" % [round(float(v), 1) for v in b[:4]])
                except Exception as e:
                    print("[shape] 读 box 出错: %s" % e)

            for i in range(n):
                b = boxes[i]
                bh = float(b[3])
                t_b = time.ticks_ms()
                reg.config_preprocess(landms[i])
                feat = reg.run(np_in)
                reg_ms = time.ticks_ms() - t_b

                who, sc = db_search(feat, names, feats)
                if who == "unknown":
                    miss += 1
                else:
                    hit += 1
                print("[%d] 脸%d h=%.0f -> %-12s score=%.4f | det=%.0fms reg=%.0fms norm=%.2f"
                      % (frames, i, bh, who, sc, det_ms, reg_ms,
                         float(np.linalg.norm(feat))))

        gc.collect()

    print("-" * 50)
    print("[done] %d 帧 | 识别 命中=%d 未命中=%d | 最慢 det=%.0fms reg=%.0fms | gc=%dKB"
          % (frames, hit, miss, det_ms, reg_ms, gc.mem_free() // 1024))


def _run():
    global _SENSOR
    try:
        main()
    except KeyboardInterrupt:
        print("[stop] 用户中断")
    except Exception as e:
        print("[FATAL] %s: %s" % (type(e).__name__, e))
    finally:
        try:
            _SENSOR.stop()
        except Exception as e:
            print("[cleanup] sensor.stop: %s" % e)
        try:
            MediaManager.deinit()
        except Exception:
            pass
        print("[done]")


if __name__ == "__main__":
    _run()
