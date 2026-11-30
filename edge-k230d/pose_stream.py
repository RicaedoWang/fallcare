"""pose_stream.py —— 一体化：姿态推理 + 骨架叠加 + JPEG 推流。

架构（双通道，这个分工是被实验逼出来的，不是随便选的）
------------------------------------------------------
  chn0  RGB565  640x360  ->  画骨架 / 压 JPEG / 走 UART 上行
  chn1  RGBP888 640x360  ->  喂 KPU 推理

为什么不能一个通道搞定：
  * JPEG 编码器不吃 RGBP888。实测 compress() 出来是满屏竖条纹，
    149 KB（同样内容 RGB565 只要 8 KB），纯垃圾。所以上行必须 RGB565。
  * KPU 要三平面 RGB888P。RGB565 只有 16 位，喂进去模型认不了。
  两个需求互斥，只能一个通道各干一件事。
  两个通道同为 640x360，视场完全一致，坐标不用换算。

坐标映射（踩过的坑）
--------------------
  aidemo.person_kp_postprocess(out, A, B, ...) 的 A 要传 [宽, 高]。
  传反了会得到 y 能到 620 的坐标（640x360 的画面里根本不存在）。
  正解：传 [W, H] = [640, 360]，返回的点直接就是画面像素坐标。

帧率预期
--------
  推理 37ms + 两次取帧 + 画线 + 压图 + UART 传 8~10KB，实测约 3~5 fps。
  比纯推流的 6~8 fps 慢，这是叠加推理的必然代价，别拿推流值去汇报。
"""

import gc
import os
import time

import nncase_runtime as nn
import ulab.numpy as np
from media.sensor import *
from media.media import *
from libs.AI2D import Ai2d
import aidemo

from machine import FPIOA, UART

# ============ 配置 ============
W, H = 640, 360
MS = 320                    # 模型输入边长
TX_PIN = 48                 # GPIO48 = UART4_TXD -> CH342K RXD1
RX_PIN = 49
PORT_NO = 4
BAUD = 921600
QUALITY = 32                # 预览帧质量；q40 实测 16 KB，传输要 173ms，压到 32 省带宽
HEARTBEAT_EVERY = 30
WARM = 50                   # AE 收敛靠连拍，skip_frames 是 NotImplementedError
CONF = 0.25                 # 人体检测置信阈值
NMS = 0.45
KP_THRESH = 0.5             # 关键点画不画的门槛
# 模型空间(320x320) -> 画面空间(640x360) 的还原比。
# 后处理函数的尺寸参数会让它自己再缩一次，实测缩出来的坐标是错的
# （框贴左边、骨架落书架上）。所以两个尺寸都传 [MS, MS] 让它别动，
# 再由我们自己乘这两个系数 —— 缩放比完全可控。
SX = W / MS                 # 2.0
SY = H / MS                 # 1.125
# ==============================

# COCO 17 点骨架连线（0-based），标准拓扑
SKELETON = [
    (5, 6), (5, 7), (7, 9), (6, 8), (8, 10),
    (5, 11), (6, 12), (11, 12),
    (11, 13), (13, 15), (12, 14), (14, 16),
    (0, 1), (0, 2), (1, 3), (2, 4),
]

BOX_COLOR = (0, 255, 0)      # RGB565 下 (R,G,B) 会被自动打包，绿框
LINE_COLOR = (255, 64, 0)
KP_COLOR = (255, 0, 255)


def write_all(uart, data):
    """UART 发送缓冲有限，大块写会只写一部分，必须循环写干净。"""
    total = 0
    n = len(data)
    mv = memoryview(data)
    while total < n:
        try:
            w = uart.write(mv[total:])
        except Exception as e:
            print("!! UART 写失败:", e)
            return total
        if w is None:
            return n
        if w == 0:
            time.sleep_ms(2)
            continue
        total += w
    return total


def draw_overlay(img, boxes, kpses):
    """把框和骨架画到 RGB565 图上。坐标从模型空间还原到画面空间。"""
    for i in range(len(boxes)):
        b = boxes[i]
        x1, y1 = int(b[0] * SX), int(b[1] * SY)
        x2, y2 = int(b[2] * SX), int(b[3] * SY)
        try:
            img.draw_rectangle(x1, y1, x2 - x1, y2 - y1, color=BOX_COLOR, thickness=3)
        except Exception:
            pass
        kps = kpses[i]
        # 骨架线
        for a, c in SKELETON:
            if kps[a][2] >= KP_THRESH and kps[c][2] >= KP_THRESH:
                try:
                    img.draw_line(int(kps[a][0] * SX), int(kps[a][1] * SY),
                                  int(kps[c][0] * SX), int(kps[c][1] * SY),
                                  color=LINE_COLOR, thickness=3)
                except Exception:
                    pass
        # 关键点
        for k in range(17):
            if kps[k][2] >= KP_THRESH:
                try:
                    img.draw_circle(int(kps[k][0] * SX), int(kps[k][1] * SY), 4,
                                    color=KP_COLOR, thickness=2)
                except Exception:
                    pass


def main():
    # ---- UART ----
    fpioa = FPIOA()
    fpioa.set_function(TX_PIN, FPIOA.UART4_TXD)
    fpioa.set_function(RX_PIN, FPIOA.UART4_RXD)
    uart = UART(UART.UART4, baudrate=BAUD, bits=UART.EIGHTBITS,
                parity=UART.PARITY_NONE, stop=UART.STOPBITS_ONE)
    print("[ok] UART4 @%d" % BAUD)

    # ---- 双通道相机 ----
    sensor = Sensor(width=1280, height=960)
    sensor.reset()
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
    sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_1)
    sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_1)
    MediaManager.init()
    sensor.run()
    print("[ok] chn0 RGB565 / chn1 RGBP888  %dx%d" % (W, H))

    # 预热：AE 只能靠连拍推动
    for i in range(WARM):
        sensor.snapshot(chn=CAM_CHN_ID_0)
    print("[ok] 预热 %d 帧" % WARM)

    # ---- 模型 ----
    kpu = nn.kpu()
    kpu.load_kmodel("/sdcard/examples/kmodel/yolov8n-pose.kmodel")
    ai2d = Ai2d(0)
    ai2d.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                        np.uint8, np.uint8)
    ai2d.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
    ai2d.build([1, 3, H, W], [1, 3, MS, MS])
    print("[ok] yolov8n-pose 就绪")

    print("-" * 46)
    print("开始。Ctrl-C 停。")
    print("-" * 46)

    seq = 0
    frames = 0
    t_win = time.ticks_ms()
    f_win = 0
    n_det = 0
    t_infer_acc = 0

    while True:
        try:
            os.exitpoint()
        except Exception:
            pass

        t0 = time.ticks_ms()
        img = sensor.snapshot(chn=CAM_CHN_ID_0)          # 输出用
        ai_img = sensor.snapshot(chn=CAM_CHN_ID_1)       # 推理用
        np_in = ai_img.to_numpy_ref()
        tensor = ai2d.run(np_in)
        t1 = time.ticks_ms()
        kpu.set_input_tensor(0, tensor)
        kpu.run()
        out = kpu.get_output_tensor(0).to_numpy()
        # 两个尺寸都传模型尺寸：让它不要自己缩，缩放在 draw_overlay 里按 SX/SY 做
        res = aidemo.person_kp_postprocess(out, [MS, MS], [MS, MS], CONF, NMS)
        t2 = time.ticks_ms()

        nbox = len(res[0]) if res[0] else 0
        if nbox:
            n_det += 1
            try:
                draw_overlay(img, res[0], res[1])
            except Exception as e:
                print("!! draw:", e)

        jpg = img.compress(quality=QUALITY)
        t3 = time.ticks_ms()
        hdr = "FRM %d %d\n" % (seq, len(jpg))
        write_all(uart, hdr.encode())
        write_all(uart, jpg)
        t4 = time.ticks_ms()

        seq += 1
        frames += 1
        f_win += 1
        t_infer_acc += (t2 - t1)

        # 收主机指令（GRAB 之类的先不处理，只清缓冲防堆）
        try:
            if uart.any():
                cmd = uart.read()
        except Exception:
            pass

        # 逐帧一行，卡住时最后这行会告诉我们卡在哪一步
        print("[f] seq=%d det=%d b=%d infer=%dms jpg=%dms uart=%dms"
              % (seq, nbox, len(jpg), t2 - t1, t3 - t2, t4 - t3))

        # 每帧回收。探针里 12 帧无阻塞就是每帧都 collect，
        # 之前改成 30 帧一次结果第 7 帧卡死，很可能就是这个差别。
        gc.collect()

        if frames % HEARTBEAT_EVERY == 0:
            el = time.ticks_ms() - t_win
            fps = f_win * 1000.0 / el if el else 0
            print("[hbt] fps=%.1f seq=%d det=%d infer=%dms bytes=%d free=%d"
                  % (fps, seq, n_det, t_infer_acc // max(1, f_win),
                     len(jpg), gc.mem_free()))
            t_win = time.ticks_ms()
            f_win = 0
            t_infer_acc = 0
            gc.collect()

    sensor.stop()
    MediaManager.deinit()
    print("done")


try:
    main()
except KeyboardInterrupt:
    print("!! 用户中断")
except Exception as e:
    print("!! FATAL:", type(e).__name__, e)
