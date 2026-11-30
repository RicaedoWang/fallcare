#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
port_listen.py —— 纯被动监听，只读不发

为什么单独写一个：port_probe.py 会敲回车、发 Ctrl-C，对 UART0（系统控制台）
有干扰风险。这个脚本只 open + read，不写一个字节。

用法：
  python port_listen.py COM5 --sec 3
  python port_listen.py COM4 COM5 --sec 3
"""

from __future__ import annotations

import argparse
import sys
import time

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import serial


def listen(port: str, baud: int, sec: float) -> None:
    print("=" * 60)
    print(f"{port} @ {baud} 8N1  被动监听 {sec:.0f}s（不写入）")
    print("=" * 60)
    try:
        ser = serial.Serial(port, baud, timeout=0.2)
    except Exception as e:
        print(f"  打不开：{e}")
        return
    try:
        buf = b""
        t0 = time.time()
        while time.time() - t0 < sec:
            chunk = ser.read(4096)
            if chunk:
                buf += chunk
        if not buf:
            print("  <- 无数据（静默：要么对端没在发，要么这不是控制台口）")
            return
        print(f"  <- {len(buf)} 字节")
        text = buf.decode("utf-8", errors="replace")
        for line in text.splitlines()[:20]:
            line = line.replace("\r", "")
            if line.strip():
                print(f"     | {line[:100]}")
        print(f"  hex: {buf[:40].hex(' ')}")
    finally:
        ser.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("ports", nargs="+")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--sec", type=float, default=3.0)
    a = ap.parse_args()
    for p in a.ports:
        listen(p, a.baud, a.sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
