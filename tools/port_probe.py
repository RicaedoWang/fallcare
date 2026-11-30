#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
port_probe.py —— 串口嗅探器：判断一个 COM 口背后是板子的哪种通道、什么固件

为什么需要它
------------
接上板子看到 COM3，但 COM3 可能是三种完全不同的东西：
  1. K230D 双核自带的 USB CDC（VID 1209:ABD1）——CanMV IDE 走这条
  2. CH342 的 A 口（UART0，系统控制台 / 调试日志）
  3. CH342 的 B 口（UART4，我们要用来传事件的那条）
分不清就会对着空气调半天。这个脚本干三件事：纯听、敲回车、发 Ctrl-C，
看板子回什么，再据此判断。

用法
----
  python port_probe.py COM3
  python port_probe.py COM3 --baud 115200 921600 460800

判读方法
--------
  回 ">>>" 或 "MicroPython"     -> MicroPython REPL，可用 Ctrl-C 打断
  回 "U-Boot" / "Starting kernel" -> 系统启动日志串口（UART0）
  回 "canmv" / "K230"           -> CanMV 相关输出
  一直静默                      -> 单向通道，或对端没在发（UART4 未接线时正常）
"""

from __future__ import annotations

import argparse
import sys
import time

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

try:
    import serial
except ImportError:
    print("缺少 pyserial：pip install pyserial")
    raise SystemExit(1)


def sniff(port: str, baud: int, listen: float = 2.0) -> None:
    print("=" * 68)
    print(f"端口 {port} @ {baud} 8N1")
    print("=" * 68)
    try:
        ser = serial.Serial(port, baud, timeout=0.2)
    except Exception as e:
        print(f"打不开：{e}")
        print("（CanMV IDE / 串口助手是否占着这个口？先断开再试）")
        return

    try:
        # 阶段一：纯听，看有没有主动输出的启动日志
        print(f"[1] 静听 {listen:.0f} 秒……")
        got = b""
        t0 = time.time()
        while time.time() - t0 < listen:
            chunk = ser.read(4096)
            if chunk:
                got += chunk
        report("静听", got)

        # 阶段二：敲回车，MicroPython REPL 会回显换行并吐提示符
        print("[2] 发送 CRLF……")
        ser.reset_input_buffer()
        ser.write(b"\r\n")
        time.sleep(0.6)
        got = ser.read(8192)
        report("回车", got)

        # 阶段三：发 Ctrl-C，REPL 会打印 KeyboardInterrupt 并给提示符
        print("[3] 发送 Ctrl-C ×2……")
        ser.write(b"\x03")
        time.sleep(0.3)
        ser.write(b"\x03")
        time.sleep(0.6)
        got = ser.read(8192)
        report("Ctrl-C", got)

        # 阶段四：问一句，看有没有 shell / 有帮助信息
        print("[4] 发送换行 + help() …")
        ser.write(b"\r\nhelp()\r\n")
        time.sleep(0.8)
        got = ser.read(8192)
        report("help", got)
    finally:
        ser.close()


def report(tag: str, data: bytes) -> None:
    if not data:
        print(f"    <- 无数据")
        return
    print(f"    <- {len(data)} 字节")
    text = data.decode("utf-8", errors="replace")
    for line in text.splitlines()[:15]:
        line = line.replace("\r", "")
        if line.strip():
            print(f"       | {line[:110]}")
    # 附带十六进制，防止是非文本协议
    print(f"       hex: {data[:48].hex(' ')}")


def guess(data_all: bytes) -> None:
    pass


def main() -> int:
    ap = argparse.ArgumentParser(description="串口嗅探：判断 COM 口背后是哪种通道")
    ap.add_argument("port", help="串口名，如 COM3")
    ap.add_argument("--baud", type=int, nargs="+", default=[115200],
                    help="一个或多个波特率，默认 115200")
    ap.add_argument("--listen", type=float, default=2.0, help="静听秒数，默认 2")
    args = ap.parse_args()

    for b in args.baud:
        sniff(args.port, b, args.listen)
    print("\n判读提示：出现 >>> 就是 MicroPython REPL；出现 U-Boot/Starting kernel 是启动日志口；")
    print("一直静默的，多半是 K230D 的 UART4（对端没接线时本来就该安静）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
