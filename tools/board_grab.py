#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
board_grab.py —— 蹲在 COM3 门口，等板子断电重连的那一两秒，把 uart_ping.py 塞进 RAM

为什么要抢
----------
板子重启后 MicroPython 会先跑 /sdcard/main.py（若有），一旦被摄像头死循环占住，
stdin 就不再被轮询 —— 实测连发 60 次 Ctrl-C、换 4 档波特率都是 0 字节回音。
所以必须趁 USB 刚枚举出来那一两秒进 raw REPL。

行为
----
1. 不硬刷：只有检测到「COM3 从设备表里消失过」才认为是真拔插，才开始抢。
   （第一轮若 --first-shot 打开，会先试一次，方便已经在等的情况）
2. 抢的方式就是 `mpremote run`：源码走 RAM，不写 /sdcard、不改 main.py，断电即复原。
3. 抓到脚本输出的标记就收工，把 mpremote 挂着，板端继续跑。

用法
----
  python tools/board_grab.py --wait-sec 7200
"""

import argparse
import os
import subprocess
import sys
import threading
import time

sys.stdout.reconfigure(encoding="utf-8")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

HIT_MARKERS = ("FallCare UART 上行链路自证", "FPIOA 绑定成功", "已发")


def log(fh, msg, echo=True):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    if echo:
        print(line, flush=True)
    fh.write(line + "\n")
    fh.flush()


def ports_now():
    try:
        import serial.tools.list_ports as lp
        return {p.device.upper() for p in lp.comports()}
    except Exception:
        return set()


def peek_boot(fh, port, sec=2.5):
    """先干听 2.5 秒：看板子重启后 COM3 上到底有没有 MICROPY 横幅。
    这一步是判据 —— 有横幅说明 REPL 就在 COM3，没横幅说明 REPL 不在这条口上，
    那么后面 mpremote 抢不到就不是"板子卡死"的锅。"""
    try:
        import serial
    except Exception:
        return
    try:
        s = serial.Serial(port, 115200, timeout=0.3)
    except Exception as e:
        log(fh, "  干听失败（口还开不了）: %s" % e)
        return
    try:
        s.dtr = False
        s.rts = False
        try:
            s.reset_input_buffer()
        except Exception:
            pass
        buf = b""
        t_end = time.time() + sec
        while time.time() < t_end:
            buf += s.read(1024)
    finally:
        s.close()
    if buf:
        log(fh, "  [开机干听] COM3 收到 %d 字节：%r" % (len(buf), buf[:120]))
    else:
        log(fh, "  [开机干听] COM3 静默 0 字节（REPL 可能不在 USB 这条口上）")


def try_grab(fh, port, script, window_sec, interval):
    """在一个时间窗内反复尝试进 raw REPL 并跑脚本。返回 True 表示板上已跑起来。"""
    t_end = time.time() + window_sec
    n = 0
    last_err = "无输出"
    while time.time() < t_end:
        n += 1
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        try:
            proc = subprocess.Popen(
                [sys.executable, "-m", "mpremote", "connect", port, "run", script],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env=env, bufsize=0,
            )
        except Exception as e:
            last_err = str(e)
            time.sleep(interval)
            continue

        hit = threading.Event()

        def reader():
            for raw in iter(proc.stdout.readline, b""):
                text = raw.decode("utf-8", "replace").rstrip()
                if not text:
                    continue
                fh.write("    | " + text + "\n")
                fh.flush()
                if any(m in text for m in HIT_MARKERS):
                    hit.set()

        threading.Thread(target=reader, daemon=True).start()

        t0 = time.time()
        while time.time() - t0 < 8:
            if hit.wait(0.2):
                break
            if proc.poll() is not None:
                break

        if hit.is_set():
            log(fh, "★ 抢到第 %d 次：脚本已在板上 RAM 里跑起来（flash 一个字节没动）" % n)
            return proc

        if proc.poll() is None:
            proc.kill()
            last_err = "8 秒无脚本输出"
        else:
            last_err = "mpremote 退出 rc=%s" % proc.returncode
        try:
            proc.wait(timeout=2)
        except Exception:
            pass
        time.sleep(interval)

    log(fh, "  这个窗口没抢到（试了 %d 次，最后一次：%s）" % (n, last_err))
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="COM3")
    ap.add_argument("--script", default=os.path.join(ROOT, "edge-k230d", "uart_ping.py"))
    ap.add_argument("--wait-sec", type=int, default=3600)
    ap.add_argument("--window", type=int, default=60, help="每次检测到拔插后抢多久")
    ap.add_argument("--interval", type=float, default=1.5)
    ap.add_argument("--first-shot", action="store_true", help="不等拔插，先就地试一次")
    ap.add_argument("--always", action="store_true",
                    help="连续轮询抢跑，不依赖'检测到拔插'事件。改名后只要板子重启过，"
                         "REPL 一空出来就会被立刻抓住。")
    ap.add_argument("--log", default=os.path.join(ROOT, "data", "board_grab.log"))
    args = ap.parse_args()

    os.makedirs(os.path.dirname(args.log), exist_ok=True)
    fh = open(args.log, "a", encoding="utf-8")
    log(fh, "-" * 56)
    log(fh, "蹲守 %s（最多 %d 分钟），先等一次真拔插" % (args.port, args.wait_sec // 60))

    UPPER = args.port.upper()
    deadline = time.time() + args.wait_sec

    if args.first_shot and UPPER in ports_now():
        log(fh, "先就地试一次（板子可能已经是好的）")
        p = try_grab(fh, args.port, args.script, 20, args.interval)
        if p:
            while p.poll() is None:
                time.sleep(1)
            return 0

    seen_gone = UPPER not in ports_now()
    log(fh, "当前 %s %s；等你拔掉侧边 Type-C 再插回" % (args.port, "不在" if seen_gone else "在线"))

    if args.always:
        log(fh, "连续轮询模式：只要板子重启过一次（main.py 已改名），REPL 空出来立刻接管")
        rounds = 0
        while time.time() < deadline:
            if UPPER not in ports_now():
                time.sleep(0.3)
                continue
            rounds += 1
            p = try_grab(fh, args.port, args.script, max(args.window, 60), args.interval)
            if p:
                log(fh, "板端脚本常驻中；PING 会一直往 COM4 灌。")
                while p.poll() is None:
                    time.sleep(1)
                return 0
            log(fh, "  第 %d 轮没抢到，继续（累计 %.0f 分钟）"
                % (rounds, (time.time() - (deadline - args.wait_sec)) / 60))
        log(fh, "轮询到期，仍未抢到。")
        return 1

    while time.time() < deadline:
        present = UPPER in ports_now()
        if not present:
            if not seen_gone:
                log(fh, "%s 掉线，等你插回来…" % args.port)
                seen_gone = True
            time.sleep(0.25)
            continue

        if seen_gone:
            log(fh, "%s 回来了，开始抢（%.0f 秒窗口）" % (args.port, args.window))
            time.sleep(0.4)   # 让 USB 枚举彻底落定
            peek_boot(fh, args.port)
            p = try_grab(fh, args.port, args.script, args.window, args.interval)
            if p:
                log(fh, "板端脚本常驻中；这之后 PING 会一直往 COM4 灌。Ctrl-C 本进程可收工。")
                while p.poll() is None:
                    time.sleep(1)
                return 0
            seen_gone = False
        time.sleep(0.3)

    log(fh, "蹲守超时，全程没等到一次拔插。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
