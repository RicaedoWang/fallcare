# -*- coding: utf-8 -*-
# =============================================================================
# face_reg.py —— K230D 端侧人脸注册（摄像头实时采，不用拷图片进板子）
#
# 官方 face_registration.py 的做法是：事先把照片放进 /sdcard/examples/utils/db_img/，
# 脚本遍历目录逐张提特征。实际用起来很不方便——得先把照片弄进板子，还得保证
# 每张只有一张脸。这里改成"人站在镜头前，脚本自己采"，采完直接落盘。
#
# 用法：
#   1) 先告诉板子要给谁注册（改名字只动这一行，不用重传脚本）：
#        open('/sdcard/face_db/_target.txt','w').write('laowang')
#   2) 站到镜头前约 1.5 米，正脸
#   3) 跑本脚本，采满 N_SHOT 张自动收工
#
# 为什么每人存多张（name__0.bin ~ name__4.bin）而不是取平均：
#   官方 database_search 是"遍历库取最高分"。存 5 张 = 同一个人 5 个特征点，
#   每次识别命中其中一个就能得高分，对光照/表情/角度的容错远好于平均成一个点。
#   平均会把不同角度揉成一个"谁都不像"的中间点，反而更容易掉到阈值以下。
#
# 实测口径（以 probe_face_smoke.py 为准，本脚本不重复声明）：
#   face_recognition.kmodel(46MB) 加载 3488 ms，单张脸特征 39 ms，特征 512 维 float32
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
from media.display import *
from machine import FPIOA, Pin
from face_recognition import FaceDetApp, FaceRegistrationApp

# ============================ 配置 ============================
W, H = 640, 360             # chn0/chn1 同尺寸：检测框坐标可以直接画到 chn0 上
MP = 320                    # face_detection_320 输入边长
MR = 112                    # face_recognition 输入边长

DB_DIR = "/sdcard/face_db/"
TARGET_FILE = DB_DIR + "_target.txt"

N_SHOT = 5                  # 每人采几张
# 门槛是一次失败试出来的：第一版照抄官方 CONF_FACE=0.50 + MIN_FACE_H=90，
# 实测 1200 帧只采到 1 张（框高 96px），之后 399 次检测全空。
# 0.50 对"人站 1.5 米外"这个场景太严，脸稍小就检不出；框高门槛也把远脸放进来了，
# 采到的还是张糊图。两头一起改：阈值贴近主程序的 0.35，尺寸门槛抬到 110。
MIN_FACE_H = 110            # 人脸框高度下限（像素）。太小 = 太远，特征不可靠
MIN_GAP_MS = 800            # 两张之间的最小间隔，拉开一点能覆盖细微表情变化
MAX_FRAMES = 1500           # 硬上限，防死循环（板子卡死只能物理复位，这条是保险丝）

CONF_FACE, NMS_FACE = 0.35, 0.30   # 跟 ai_mix.py / probe_face_rec.py 保持一致

KM_FACE = "/sdcard/examples/kmodel/face_detection_320.kmodel"
KM_REG = "/sdcard/examples/kmodel/face_recognition.kmodel"
FACE_ANCHOR_FILE = "/sdcard/examples/utils/prior_data_320.bin"

WARM = 40                   # 预热帧，让 AE 收敛。不预热采到的脸偏暗，特征飘

DISP_H = 480                # ST7701 屏高，画面 640x360 居中（上下各留 60）
BL_PIN = 5                  # 背光 GPIO

_SENSOR = None

# 板载屏上叠状态字。draw_string_advanced 的 bg_color 实测不生效（画出来还是透明底），
# 所以底色必须自己用 draw_rectangle(fill=True) 铺一层黑，否则暗场景下文字直接消失。
def draw_ui(img, n, bh, shot):
    try:
        img.draw_rectangle(8, 8, 320, 46, color=(0, 0, 0), fill=True)
        if n == 0:
            txt, fg = "NO FACE   %d/%d" % (shot, N_SHOT), (255, 80, 80)
        elif n > 1:
            txt, fg = "%d FACES   %d/%d" % (n, shot, N_SHOT), (255, 205, 0)
        elif bh < MIN_FACE_H:
            txt, fg = "TOO FAR %d   %d/%d" % (int(bh), shot, N_SHOT), (255, 205, 0)
        else:
            txt, fg = "OK  h=%d   %d/%d" % (int(bh), shot, N_SHOT), (0, 230, 120)
        img.draw_string_advanced(16, 14, 30, txt, color=fg)
    except Exception:
        pass


def main():
    global _SENSOR

    # ---------------- 读目标姓名 ----------------
    name = "unknown"
    try:
        f = open(TARGET_FILE, "r")
        name = f.read().strip()
        f.close()
    except Exception:
        pass
    if not name or name == "unknown":
        print("[FATAL] 没有目标姓名。先在 REPL 里执行：")
        print("        open('%s','w').write('laowang')" % TARGET_FILE)
        return

    # 目录不存在就建。CanMV 的 os 模块有 mkdir。
    try:
        os.mkdir(DB_DIR)
        print("[ok] 建目录 %s" % DB_DIR)
    except Exception:
        pass

    print("[reg] 目标 = %s，每人采 %d 张" % (name, N_SHOT))

    # ---------------- 相机 ----------------
    # 双通道：chn0 RGB565 只上屏，chn1 RGBP888 只喂模型。
    # 格式不能混用（chn0 要 JPEG/上屏，chn1 要 KPU 认的 RGBP888），这是实测出来的。
    sensor = Sensor(width=1280, height=960)
    _SENSOR = sensor
    sensor.reset()
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
    sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_1)
    sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_1)

    # 屏必须在 MediaManager.init 之前 init，show_image 必须在 sensor.run 之后调。
    # 顺序错了会永久阻塞在 C 层（Ctrl-C 都进不去），这个坑付过两次物理复位。
    disp_ok = False
    try:
        Display.init(Display.ST7701, to_ide=False)
        fpioa = FPIOA()
        fpioa.set_function(BL_PIN, getattr(fpioa, "GPIO%d" % BL_PIN))
        Pin(BL_PIN, Pin.OUT, pull=Pin.PULL_DOWN, drive=7).value(1)
        disp_ok = True
        print("[ok] 屏 %dx%d 背光已开" % (Display.width(), Display.height()))
    except Exception as e:
        print("[warn] 屏没起来（%s），只能看日志" % e)

    try:
        MediaManager.init()
    except Exception as e:
        print("[info] MediaManager.init: %s" % e)
    sensor.run()
    print("[ok] chn0 %dx%d RGB565 / chn1 %dx%d RGBP888 disp=%s"
          % (W, H, W, H, disp_ok))

    for i in range(WARM):
        sensor.snapshot(chn=CAM_CHN_ID_0)
    print("[ok] 预热 %d 帧 gc=%dKB" % (WARM, gc.mem_free() // 1024))

    # ---------------- 两个模型 ----------------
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
    print("[ok] face_rec 就绪 %.0f ms  gc=%dKB"
          % (time.ticks_ms() - t0, gc.mem_free() // 1024))

    print("-" * 50)
    print("请正对镜头（正脸、别戴帽子、别背光），屏上出现绿色 OK 才会采")
    print("采满 %d 张自动结束" % N_SHOT)
    print("-" * 50)

    shot = 0
    frames = 0
    t_last = 0
    t_start = time.ticks_ms()
    # 画框用的是"上一次检测的结果"，所以这几项要在循环外先初始化
    n_det = 0
    bh_det = 0.0
    boxes = None

    while True:
        try:
            os.exitpoint()
        except KeyboardInterrupt:
            raise
        except Exception:
            pass

        frames += 1

        # 每 3 帧检测一次：注册场景人站着不动，没必要帧帧跑
        if frames % 3 == 0:
            np_in = sensor.snapshot(chn=CAM_CHN_ID_1).to_numpy_ref()
            t_det = time.ticks_ms()
            boxes, landms = det.run(np_in)
            dt_det = time.ticks_ms() - t_det
            n = len(boxes) if boxes else 0
            n_det = n
            bh_det = float(boxes[0][3]) if n >= 1 else 0.0

            if n == 0:
                print("[%d] 未检测到人脸（det %.0f ms）" % (frames, dt_det))
            elif n > 1:
                # 官方例程在这里也要求只能有一张脸，否则拒绝注册——多人时会张冠李戴
                print("[%d] 检测到 %d 张脸，注册时画面里只能有一个人" % (frames, n))
            else:
                now = time.ticks_ms()
                if bh_det < MIN_FACE_H:
                    print("[%d] 脸太小 h=%.0f（需>=%d），靠近一点"
                          % (frames, bh_det, MIN_FACE_H))
                elif now - t_last < MIN_GAP_MS:
                    pass
                else:
                    t_reg = time.ticks_ms()
                    reg.config_preprocess(landms[0])
                    feat = reg.run(np_in)
                    dt_reg = time.ticks_ms() - t_reg

                    if len(feat) != 512:
                        # 第一版这里是"打印 WARN 但照样落盘"，等于把垃圾写进库。
                        # 维度不对说明 affine 或输入出问题了，必须拒绝。
                        print("[WARN] 特征维度异常 %d（期望 512），跳过" % len(feat))
                    else:
                        path = "%s%s__%d.bin" % (DB_DIR, name, shot)
                        with open(path, "wb") as fh:
                            fh.write(feat.tobytes())
                        shot += 1
                        t_last = now
                        print("[%d] 采到第 %d/%d 张  h=%.0f det=%.0fms reg=%.0fms "
                              "norm=%.2f -> %s"
                              % (frames, shot, N_SHOT, bh_det, dt_det, dt_reg,
                                 float(np.linalg.norm(feat)), path.split("/")[-1]))

                        if shot >= N_SHOT:
                            break

        # 上屏：chn0 单独取一帧，把上一轮检测到的框画上去。
        # 只为了让人自己看见"对没对上"，框延迟 3 帧无所谓。
        if disp_ok:
            try:
                img = sensor.snapshot(chn=CAM_CHN_ID_0)
                if n_det >= 1 and boxes is not None:
                    for i in range(n_det):
                        b = boxes[i]
                        img.draw_rectangle(int(b[0]), int(b[1]),
                                           int(b[2]), int(b[3]),
                                           color=(0, 255, 0), thickness=3)
                draw_ui(img, n_det, bh_det, shot)
                Display.show_image(img, 0, (DISP_H - H) // 2)
            except Exception:
                pass

        if frames >= MAX_FRAMES:
            print("[warn] 到帧上限 %d，只采到 %d/%d 张" % (MAX_FRAMES, shot, N_SHOT))
            break

        gc.collect()

    el = time.ticks_ms() - t_start
    print("-" * 50)
    if shot >= N_SHOT:
        print("[done] %s 注册完成 %d 张，耗时 %.1f s"
              % (name, shot, el / 1000.0))
        try:
            print("[done] 库内文件：%s" % os.listdir(DB_DIR))
        except Exception as e:
            print("[done] 列目录失败: %s" % e)
    else:
        print("[fail] 只采到 %d/%d 张" % (shot, N_SHOT))


def _run():
    global _SENSOR
    try:
        main()
    except KeyboardInterrupt:
        print("[stop] 用户中断")
    except Exception as e:
        print("[FATAL] %s: %s" % (type(e).__name__, e))
    finally:
        # 只 stop 相机，不 deinit 模型：BUG-025 实测 deinit 之后重建 KPU 会死锁，
        # 本脚本跑完就退出，没必要冒这个风险。
        try:
            _SENSOR.stop()
        except Exception as e:
            print("[cleanup] sensor.stop: %s" % e)
        try:
            Display.deinit()
        except Exception:
            pass
        try:
            MediaManager.deinit()
        except Exception:
            pass
        print("[done]")


if __name__ == "__main__":
    _run()
