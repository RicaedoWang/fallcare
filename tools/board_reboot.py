#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""board_reboot.py —— 通过 COM5（大核 rt-smart 的 msh shell）硬重启 K230D。

为什么需要它
------------
COM3 的 MicroPython REPL 一旦卡在 KPU/nncase 阻塞里，Ctrl-B / Ctrl-C 全都没反应，
只能靠 `reboot`。而 reboot 只能从 msh 发 —— 也就是 CH342-A 那一路（COM5）。

顺带解决另一个老问题：COM3 上悬着的写 IRP 会让后续进程 write() 永久阻塞
（表现为「信号灯超时时间已到」）。reboot 会触发 `usb disconnect`，主机侧
pending 的 IRP 一并清掉，比拔插 USB 省事。
"""

import sys
import time

sys.stdout.reconfigure(encoding="utf-8")

import serial  # noqa: E402

PORT = sys.argv[1] if len(sys.argv) > 1 else "COM5"
BAUD = 115200


def main():
    try:
        s = serial.Serial(PORT, BAUD, timeout=0.2, write_timeout=3,
                          dsrdtr=False, rtscts=False, xonxoff=False)
    except Exception as exc:
        print("[FATAL] 打不开 %s: %s" % (PORT, exc))
        return 1

    try:
        time.sleep(0.2)
        s.reset_input_buffer()
        s.write(b"reboot\r")
        print("[msh] reboot sent")
        time.sleep(1.2)
        try:
            s.read(4096)
        except Exception:
            pass
    finally:
        try:
            s.close()
        except Exception:
            pass

    print("[wait] 等板子走完 U-Boot -> OpenSBI -> CanMV")
    return 0


if __name__ == "__main__":
    sys.exit(main())
