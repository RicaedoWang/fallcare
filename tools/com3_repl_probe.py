#!/usr/bin/env python3
"""COM3 通道性质判定：它到底是不是 MicroPython REPL。

OpenMV / CanMV 的 IDE 连接流程，第一步就是接管串口的 REPL：
按 Ctrl-C 打断正在运行的程序，读回一个 `>>>` 提示符。
所以「COM3 能不能回 >>>」这件事，直接决定 IDE 能不能连上。

本脚本只读不改：不写文件、不执行任何会落盘的操作。
唯一的副作用是 Ctrl-C 会打断板子当前正在跑的程序（断电重启即恢复出厂 demo）。
"""

import sys
import time

sys.stdout.reconfigure(encoding="utf-8")

import serial  # noqa: E402

PORT = sys.argv[1] if len(sys.argv) > 1 else "COM3"


def drain(ser, seconds):
    """把串口里这段时间收到的字节全捞出来。"""
    buf = b""
    t0 = time.time()
    while time.time() - t0 < seconds:
        n = ser.in_waiting
        if n:
            buf += ser.read(n)
        else:
            time.sleep(0.02)
    return buf


def show(tag, data):
    if not data:
        print("  %-22s <0 字节>" % tag)
        return
    text = data.decode("utf-8", "replace")
    printable = sum(1 for c in text if c.isprintable() or c in "\r\n")
    print("  %-22s %d 字节（可打印 %d%%）" % (tag, len(data), printable * 100 // max(1, len(text))))
    head = text[:300].replace("\r", "\\r").replace("\n", "\\n")
    print("      原文: %s" % head)


def main():
    print("=" * 60)
    print("端口: %s" % PORT)
    print("=" * 60)

    try:
        ser = serial.Serial(PORT, 115200, timeout=0.1)
    except Exception as e:
        print("!! 打不开 %s: %s" % (PORT, e))
        print("   说明有别的程序（比如 IDE）正占着它。")
        return

    try:
        # 1. 先被动听，看板子自己在说什么（出厂 demo 可能一直在打印）
        ser.dtr = True
        ser.rts = True
        print("\n[1] 被动监听 2 秒（DTR/RTS 已置位）")
        show("被动", drain(ser, 2.0))

        # 2. 敲回车，看有没有 REPL 回显
        print("\n[2] 发一个回车 (0x0D)")
        ser.write(b"\r")
        ser.flush()
        show("回车后", drain(ser, 1.5))

        # 3. Ctrl-C 打断当前程序，看会不会回 >>> 提示符
        print("\n[3] 发 Ctrl-C (0x03) —— 打断板子正在跑的程序")
        ser.write(b"\x03")
        ser.flush()
        show("Ctrl-C 后", drain(ser, 1.5))

        # 4. Ctrl-C 再来一次 + 回车，标准 pyboard 握手动作
        print("\n[4] 再发 Ctrl-C + 回车")
        ser.write(b"\x03\x03\r")
        ser.flush()
        data = drain(ser, 2.0)
        show("二次握手", data)

        # 5. 最后再确认一次被动状态
        print("\n[5] 再被动等 1 秒")
        show("收尾", drain(ser, 1.0))

        verdict = "静默 —— 这个口不是 REPL，或板子没在跑 REPL"
        if b">>>" in data or b">>>" in b"":
            verdict = "命中 >>> —— 这就是 REPL，IDE 应该能连"
        print("\n" + "=" * 60)
        print("结论: %s" % verdict)
        print("=" * 60)
    finally:
        ser.close()


if __name__ == "__main__":
    main()
