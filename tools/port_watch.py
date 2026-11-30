#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""port_watch.py —— 只监视端口枚举，**绝不打开串口**。

为什么单独写这个：板子卡在 C 层时，主机侧对 COM3 的 open() 会阻塞在
Windows 驱动里，进程变成杀不掉的僵尸（taskkill 报"没有此进程的实例"，
但 tasklist 还能看到）。这个僵尸会一直占着 COM3，后面谁都打不开。

所以"等板子恢复"这件事必须用**不碰串口**的方式等：
只调 serial.tools.list_ports.comports()（读注册表，安全），
看 COM3 有没有先消失、再出现。

消失过 = USB 真的重新枚举了 = 旧句柄一定被驱动释放了
        = 那个僵尸进程就算没死，也再占不住端口。

用法：
    python tools/port_watch.py --port COM3 --wait 900
退出码：0 = 看到"消失→回来"，1 = 一直没等到
"""

import argparse
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")

import serial.tools.list_ports as list_ports  # noqa: E402


def present(dev):
    return any(p.device == dev for p in list_ports.comports())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="COM3")
    ap.add_argument("--wait", type=float, default=900)
    ap.add_argument("--poll", type=float, default=0.5)
    args = ap.parse_args()

    t0 = time.time()
    print("[watch] 盯着 %s，等它消失再回来（最多 %.0f 秒）…" % (args.port, args.wait))
    sys.stdout.flush()

    gone = False
    while time.time() - t0 < args.wait:
        if present(args.port):
            if gone:
                print("[watch] %.1fs：%s 回来了 → USB 已重新枚举，可以部署"
                      % (time.time() - t0, args.port))
                sys.stdout.flush()
                return 0
        else:
            if not gone:
                print("[watch] %.1fs：%s 消失（板子正在重启）"
                      % (time.time() - t0, args.port))
                sys.stdout.flush()
            gone = True
        time.sleep(args.poll)

    print("[watch] %.0f 秒没等到重新枚举" % args.wait)
    sys.stdout.flush()
    return 1


if __name__ == "__main__":
    sys.exit(main())
