#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
uart_ping_listen.py —— 同时监听多个 COM 口，抓板端 PING，定死端口归属

背景
----
板端 edge-k230d/uart_ping.py 往 UART4（GPIO48/49）打 "FALLCARE-PING ..."。
CH342K 在 Windows 上装出两个口：A 口通 UART0（控制台），B 口通 UART4。
到底哪个是 B，靠"哪个口收到 PING"来定，不靠猜。

关键设计
----
波特率不匹配时收到的是**乱码，不是空白**。所以只要 `raw > 0`，
就已经证明"引脚配对了、线通了"，剩下的只是调波特率。
因此本工具把收到的每一个字节都记进日志，命中与否都给证据。

用法
----
    python tools/uart_ping_listen.py --ports COM4 COM5 --sec 540
    python tools/uart_ping_listen.py --ports COM4 --bauds 115200 --sec 30

日志
----
默认 data/uart_ping.log，追加写。任何时候都能回看，不受窗口期限制。
"""

import argparse
import os
import sys
import threading
import time

try:
    import serial
except ImportError:
    sys.stderr.write("缺 pyserial，先 pip install pyserial\n")
    raise

KEY = b"FALLCARE-PING"


class Log(object):
    def __init__(self, path):
        self.lock = threading.Lock()
        self.path = path
        if path:
            d = os.path.dirname(os.path.abspath(path))
            if d and not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
            self.f = open(path, "a", encoding="utf-8")
            self.f.write("\n===== %s 启动监听 =====\n"
                         % time.strftime("%Y-%m-%d %H:%M:%S"))
            self.f.flush()

    def write(self, s):
        with self.lock:
            if not self.path:
                return
            self.f.write(s + "\n")
            self.f.flush()


class PortSniffer(threading.Thread):
    def __init__(self, port, bauds, seg, deadline, out, lock, log):
        threading.Thread.__init__(self)
        self.daemon = True
        self.port = port
        self.bauds = bauds
        self.seg = seg
        self.deadline = deadline
        self.out = out
        self.lock = lock
        self.log = log
        self.hits = []
        self.raw_bytes = 0
        self.samples = []          # 收到的原始片段，用来看是不是乱码
        self.error = ""
        self.done = False

    def _note(self, baud, chunk):
        self.raw_bytes += len(chunk)
        if len(self.samples) < 6:
            self.samples.append(chunk[:80])
            self.log.write("[RAW] %s @%d len=%d %r"
                           % (self.port, baud, len(chunk), chunk[:80]))

    def run(self):
        idx = 0
        while time.time() < self.deadline and not self.done:
            baud = self.bauds[idx % len(self.bauds)]
            idx += 1
            try:
                ser = serial.Serial(self.port, baud, timeout=0.05)
            except Exception as e:
                self.error = "打开失败: %s" % e
                time.sleep(0.5)
                continue

            seg_end = min(time.time() + self.seg, self.deadline)
            buf = b""
            try:
                while time.time() < seg_end:
                    try:
                        chunk = ser.read(256)
                    except (serial.SerialException, OSError) as e:
                        # 设备被拔掉/被别的进程抢走时，read() 会抛
                        # GetOverlappedResult failed。以前这里没接，
                        # 线程直接死掉 + 句柄泄漏，整个扫描废掉。
                        self.error = "读失败(掉线或被占用): %s" % str(e)[:60]
                        break
                    if not chunk:
                        continue
                    self._note(baud, chunk)
                    buf += chunk
                    if KEY in buf:
                        i = buf.find(KEY)
                        j = buf.find(b"\n", i)
                        line = buf[i:j if j > 0 else i + 120]
                        text = line.decode("utf-8", "replace").strip()
                        with self.lock:
                            self.hits.append((baud, text))
                            self.out.setdefault(self.port, []).append((baud, text))
                        print("  [HIT] %s @%d  %s" % (self.port, baud, text))
                        self.log.write("[HIT] %s @%d  %s" % (self.port, baud, text))
                        self.done = True
                        return
                    if len(buf) > 8192:
                        buf = buf[-2048:]
            finally:
                try:
                    ser.close()
                except Exception:
                    pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ports", nargs="+", default=["COM4", "COM5"])
    ap.add_argument("--bauds", default="115200,921600")
    ap.add_argument("--seg", type=float, default=2.5,
                    help="每个波特率监听多久再轮换（秒）")
    ap.add_argument("--sec", type=float, default=30.0,
                    help="总监听时长（秒）")
    ap.add_argument("--log", default="data/uart_ping.log",
                    help="收包日志，空字符串表示不写")
    a = ap.parse_args()

    bauds = [int(x) for x in a.bauds.split(",") if x.strip()]
    deadline = time.time() + a.sec
    log = Log(a.log)

    print("监听端口 %s" % ", ".join(a.ports))
    print("候选波特率 %s，每 %.1f 秒轮换，共听 %.0f 秒"
          % (", ".join(str(b) for b in bauds), a.seg, a.sec))
    print("日志 %s" % (a.log or "(不写)"))
    print("现在请在 CanMV IDE 里运行 edge-k230d/uart_ping.py")
    print("-" * 60)
    log.write("ports=%s bauds=%s seg=%.1f sec=%.0f"
              % (",".join(a.ports), ",".join(str(b) for b in bauds), a.seg, a.sec))

    out = {}
    lock = threading.Lock()
    sniffers = [PortSniffer(p, bauds, a.seg, deadline, out, lock, log)
                for p in a.ports]
    for s in sniffers:
        s.start()
    for s in sniffers:
        s.join(timeout=a.sec + 5)

    print("-" * 60)
    print("结论")
    print("%-8s %-10s %-10s %s" % ("端口", "状态", "收到字节", "判定"))
    for s in sniffers:
        if s.hits:
            baud = s.hits[0][0]
            verdict = "**UART4 数据口**（@%d）" % baud
            state = "命中"
        elif s.error and s.raw_bytes == 0:
            verdict = s.error
            state = "打开失败"
        elif s.raw_bytes > 0:
            verdict = "有字节但非 PING -> 线和引脚对了，波特率没对上"
            state = "噪声"
        else:
            verdict = "静默（板端没跑 / 引脚不对 / 没接线）"
            state = "无"
        print("%-8s %-10s %-10d %s" % (s.port, state, s.raw_bytes, verdict))
        log.write("RESULT %s state=%s raw=%d %s"
                  % (s.port, state, s.raw_bytes, verdict))
        for smp in s.samples[:3]:
            print("         样例: %r" % smp[:40])

    hits = [p for p in out if out[p]]
    noisy = [s.port for s in sniffers if not s.hits and s.raw_bytes > 0]
    print()
    if len(hits) == 1:
        p = hits[0]
        baud = out[p][0][0]
        print("定论：%s = UART4 上行口，波特率 %d 可用。" % (p, baud))
        print("下一步：把 FALLCARE_PORT=%s FALLCARE_BAUD=%d 写进 .env。" % (p, baud))
        log.write("VERDICT OK port=%s baud=%d" % (p, baud))
    elif len(hits) > 1:
        print("异常：多个口都收到 PING，TX 被并到了两条线上，先查接线。")
        log.write("VERDICT MULTI %s" % ",".join(hits))
    elif noisy:
        print("半通：%s 有字节但解不出 PING。" % ",".join(noisy))
        print("这说明引脚和线都是对的，只是波特率没撞上。")
        print("下一步：板端只留 115200 跑，PC 端 --bauds 115200 再测一次。")
        log.write("VERDICT NOISY %s" % ",".join(noisy))
    else:
        print("没收到。按顺序排查：")
        print("  1) 板端脚本是否真跑起来了（IDE 里有没有 '第 N 轮' 和 '已发 N 次'）")
        print("  2) 两根线是否都插着（接口2 不带供电，接口1 必须同时插）")
        print("  3) 板端 REPL 有没有 '!! FPIOA 绑定失败' 或 '!! 写入失败'")
        log.write("VERDICT SILENT")
    return 0


if __name__ == "__main__":
    sys.exit(main())
