"""cam_stream.py —— K230D 摄像头取流上行（CanMV / MicroPython）

干什么
------
把板载 GC2093 的画面压成 JPEG，从 UART4 一路推给 PC 主机：

    FRM <seq> <len>\n<len 字节 JPEG>    预览帧，连续不断，最高帧率
    SNP <seq> <len>\n<len 字节 JPEG>    抓拍帧，只有收到 GRAB 才发，质量更高
    HBT {"fps":..,"mem_free":..}\n      心跳，每 N 帧一次

三个数字都是实测来的，不是拍的
------------------------------
1. 摄像头：`find sensor gc2093_csi2, type 10, output 1280x960@90`
2. 640x360 + RGB565 + quality=40 → 单帧 8382 字节（探针实测）
3. 921600 8N1 的净吞吐 ≈ 92160 B/s，8402 B/帧 → 理论上限约 11 fps

所以别在主机上抱怨帧率低，这是 UART 的物理上限，不是代码写得烂。

为什么要 os.exitpoint()
-----------------------
上一轮 BUG-013 就是栽在这：main.py 的 LVGL 死循环里从不调 os.exitpoint()，
MicroPython 的协作式退出机制失效，Ctrl-C 永远进不去 REPL，板子只好按 RESET。
这个脚本是长跑的，必须每轮让出一次退出检查，否则同样锁死。

怎么跑
------
RAM 运行（不写 /sdcard，断电即复原）：

    mpremote connect COM3 run edge-k230d/cam_stream.py

要停：Ctrl-C（能进 REPL），或从主机发 STOP 指令。
"""

import os
import sys
import time
import gc

# ============ 配置区 ============
TX_PIN = 48          # GPIO48 = UART4_TXD，接 CH342K 的 RXD1（原理图实证）
RX_PIN = 49          # GPIO49 = UART4_RXD，接 CH342K 的 TXD1
PORT_NO = 4
BAUD = 921600        # 115200 时一帧要 0.7 秒，做不了预览

WIDTH = 640          # K230D 官方例程注明可降到 640x360，1280 太吃带宽
HEIGHT = 360
PREVIEW_QUALITY = 40    # 实测 8382 B/帧
SNAP_QUALITY = 85       # 抓拍要能看清人，宁可慢

HEARTBEAT_EVERY = 50    # 每 50 帧发一次心跳
GC_EVERY = 30           # 每 30 帧回收一次（太频繁反而费 CPU）
SKIP_FRAMES = 5         # 启动先丢掉几帧，等自动曝光稳定
# ================================


def write_all(uart, data):
    """把数据写干净。

    UART 的发送缓冲有限，大块写入可能只写进去一部分。如果不管返回值，
    帧就会缺尾巴，主机那边解析器会一直等一个收不满的长度——很难查。
    """
    total = 0
    n = len(data)
    mv = memoryview(data)
    while total < n:
        try:
            w = uart.write(mv[total:])
        except Exception as e:
            print("!! UART 写失败: %s" % e)
            return total
        if w is None:          # 某些实现不返回写入长度，当作已全写
            return n
        if w == 0:
            time.sleep_ms(2)   # 等 TX 腾空，别空转烧 CPU
            continue
        total += w
    return total


def send_binary(uart, kind, seq, body):
    """发一个二进制帧：`\\nKIND seq len\\n<body>`。

    开头那个换行千万别省。JPEG 二进制结束后紧跟下一个 `FRM`，两者之间没有
    任何分隔符；主机半路接入串口时，第一行会是「上一帧尾巴 + FRM 53 8440」，
    前缀判断认不出，帧头就被吞了。补一个换行，主机按行切时帧头必然落在行首。
    """
    header = "\n%s %d %d\n" % (kind, seq, len(body))
    write_all(uart, header.encode() + body)


def main():
    # ---- 退出检查：必须在最开始打开，否则后面 Ctrl-C 无效 ----
    try:
        os.exitpoint(os.EXITPOINT_ENABLE)
        print("[init] exitpoint 已启用，Ctrl-C 可退出")
    except Exception as e:
        print("[warn] exitpoint 不可用: %s（只好靠 RESET 了）" % e)

    print("=" * 52)
    print("FallCare 摄像头取流")
    print("  分辨率 %dx%d  RGB565  预览质量 %d" % (WIDTH, HEIGHT, PREVIEW_QUALITY))
    print("  链路 UART%d @%d  TX=GPIO%d RX=GPIO%d" % (PORT_NO, BAUD, TX_PIN, RX_PIN))

    # ---- 1. 先把 UART 搭起来 ----
    from machine import UART, FPIOA
    fpioa = FPIOA()
    try:
        tx_fn = getattr(fpioa, "UART%d_TXD" % PORT_NO)
        rx_fn = getattr(fpioa, "UART%d_RXD" % PORT_NO)
        fpioa.set_function(TX_PIN, tx_fn)
        fpioa.set_function(RX_PIN, rx_fn)
        print("[ok] FPIOA pin%d->UART%d_TXD, pin%d->UART%d_RXD"
              % (TX_PIN, PORT_NO, RX_PIN, PORT_NO))
    except Exception as e:
        print("!! FPIOA 绑定失败: %s" % e)
        return

    try:
        uart_id = getattr(UART, "UART%d" % PORT_NO)
    except AttributeError:
        print("!! 固件里没有 UART%d 常量" % PORT_NO)
        return

    try:
        uart = UART(uart_id, baudrate=BAUD, bits=UART.EIGHTBITS,
                    parity=UART.PARITY_NONE, stop=UART.STOPBITS_ONE)
        print("[ok] UART 打开 @%d" % BAUD)
    except Exception as e:
        print("!! UART 打开失败: %s" % e)
        return

    # ---- 2. 摄像头 ----
    from media.sensor import Sensor, CAM_CHN_ID_0
    from media.media import MediaManager

    sensor = None
    try:
        sensor = Sensor(width=1280, height=960)
        sensor.reset()
        sensor.set_framesize(width=WIDTH, height=HEIGHT, chn=CAM_CHN_ID_0)
        sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
        MediaManager.init()
        sensor.run()
        print("[ok] 摄像头已启动 %dx%d" % (WIDTH, HEIGHT))
    except Exception as e:
        print("!! 摄像头初始化失败: %s: %s" % (type(e).__name__, e))
        return

    # 丢几帧等曝光稳定，否则第一帧往往是黑的
    try:
        sensor.skip_frames(SKIP_FRAMES)
        print("[ok] 跳过 %d 帧等曝光稳定" % SKIP_FRAMES)
    except Exception:
        pass

    # ---- 3. 主循环 ----
    seq = 0
    snap_seq = 0
    frames = 0
    t_last = time.time()          # 上一个统计窗口起点
    frames_last = 0
    t_boot = time.time()
    err_send = 0

    print("-" * 52)
    print("开始推流。Ctrl-C 停止。")
    print("-" * 52)

    while True:
        # 每一轮让出一次退出检查。BUG-013 的教训，这一行不能省。
        try:
            os.exitpoint()
        except Exception:
            pass

        try:
            # --- 3.1 收主机指令（非阻塞）---
            try:
                cmd = uart.read()
            except Exception:
                cmd = None

            if cmd:
                if b"STOP" in cmd:
                    print("[cmd] 收到 STOP，退出")
                    break
                if b"GRAB" in cmd:
                    snap = sensor.snapshot(chn=CAM_CHN_ID_0)
                    jpg = snap.compress(quality=SNAP_QUALITY)
                    snap_seq += 1
                    send_binary(uart, "SNP", snap_seq, jpg)
                    print("[snap] #%d %d B" % (snap_seq, len(jpg)))

            # --- 3.2 预览帧 ---
            img = sensor.snapshot(chn=CAM_CHN_ID_0)
            jpg = img.compress(quality=PREVIEW_QUALITY)
            seq += 1
            send_binary(uart, "FRM", seq, jpg)
            frames += 1

            # --- 3.3 心跳与统计 ---
            if frames % HEARTBEAT_EVERY == 0:
                now = time.time()
                span = now - t_last
                fps = (frames - frames_last) / span if span > 0 else 0.0
                t_last = now
                frames_last = frames
                hbt = ('HBT {"dev":"k230d-01","fps":%.1f,"mem_free":%d,'
                       '"seq":%d,"up_s":%d}\n'
                       % (fps, gc.mem_free(), seq, int(now - t_boot)))
                try:
                    uart.write(hbt.encode())
                except Exception:
                    pass
                print("[hbt] fps=%.1f mem=%d seq=%d" % (fps, gc.mem_free(), seq))

            if frames % GC_EVERY == 0:
                gc.collect()

        except KeyboardInterrupt:
            print("\n[stop] Ctrl-C，退出")
            break
        except Exception as e:
            # 单帧出错不能让整个流挂掉，但也不能默默吞：打出来，继续跑
            err_send += 1
            print("!! 帧 %d 出错（累计 %d）: %s: %s"
                  % (frames, err_send, type(e).__name__, e))
            if err_send > 50:
                print("!! 连续出错太多次，退出")
                break
            time.sleep_ms(50)

    # ---- 4. 收尾 ----
    print("-" * 52)
    print("共推 %d 帧预览 / %d 张抓拍，运行 %d 秒"
          % (frames, snap_seq, int(time.time() - t_boot)))
    try:
        sensor.stop()
        MediaManager.deinit()
        print("[ok] 摄像头已停止")
    except Exception as e:
        print("[warn] 摄像头收尾: %s" % e)
    try:
        uart.deinit()
    except Exception:
        pass
    print("再见。没写 /sdcard，断电重启即复原。")


main()
