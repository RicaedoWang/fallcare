#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""board_intr.py —— 把正在跑的 MicroPython 脚本 Ctrl-C 掉，退回 REPL。

什么时候用
----------
mpremote 被 kill（或崩了）之后，板子上的脚本还在 RAM 里转，COM3 一直处于
"raw REPL 执行中"状态。这时 repl_exec 进不去（等不到 'raw REPL; CTRL-B'），
board_reboot 也没用——因为大核 msh 经常跟小核一起被拖死，reboot 发出去没人接。

唯一的路是从 COM3 发 Ctrl-C。脚本里只要调了 os.exitpoint()，这一下就能进去；
cam_stream.py 是调了的（每轮一次），所以能正常退到收尾流程。

用法
----
    python tools/board_intr.py           # COM3，打三次 Ctrl-C，然后 Ctrl-B
    python tools/board_intr.py COM3
"""

import sys
import time

sys.stdout.reconfigure(encoding="utf-8")

import serial

PORT = sys.argv[1] if len(sys.argv) > 1 else "COM3"


def main():
    try:
        s = serial.Serial(PORT, 115200, timeout=0.6)
    except Exception as e:
        print("[FATAL] 打不开 %s: %s" % (PORT, e))
        print("        多半是还有进程攥着句柄，先把它找出来杀掉")
        return 1

    try:
        s.reset_input_buffer()

        # 1) 连打三次 Ctrl-C。第一下打断当前帧，第二下打断收尾，第三下打断一切残余。
        #    中间留够时间让 sensor/media 的收尾跑完，别急着发下一个。
        for i in range(3):
            s.write(b"\x03")
            time.sleep(0.9)
            got = s.read(4000)
            if got:
                tail = got.decode("utf-8", "replace").strip()
                print("[ctrl-c %d] %s" % (i + 1, tail[-300:].replace("\r\n", " | ")))

        # 2) Ctrl-B 进 raw REPL，验证真的回来了
        s.write(b"\x02")
        time.sleep(0.5)
        resp = s.read(4000).decode("utf-8", "replace")
        if "raw REPL" in resp:
            print("[ok] 已回到 raw REPL，板子可以接受新脚本了")
        elif ">>>" in resp:
            print("[ok] 已回到普通 REPL（>>>）")
        else:
            print("[warn] 没看到 REPL 提示符，收到: %r" % resp[-200:])
            print("       再不行就只能物理断电了")

        # 3) 退出 raw REPL，留一个干净的普通人机界面给下一次连接
        s.write(b"\x02")
        time.sleep(0.2)
    finally:
        s.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
