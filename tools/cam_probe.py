#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cam_probe.py —— 摄像头链路实测工具（PC 侧）

跟 serial_log.py 的区别
-----------------------
serial_log 是"人盯着看事件"的工具，逐条打印；预览帧一秒七八张，用它看就是刷屏。
这个工具是"量数字"的：跑 N 秒，只吐一份总结——收了多少帧、fps 多少、单帧多少字节、
丢了几个 seq、首帧错位花了多久才对齐。

为什么首帧一定错位
------------------
串口是字节流，没有包边界。半路接入时第一段数据是从某张 JPEG 的中间开始的，
那一段会被当成垃圾行处理，直到撞上一个真正的 `FRM <seq> <len>` 头才对齐。
这不是 bug，是字节流的固有代价。所以要量出"几十毫秒就对齐了"，而不是当它没发生。

用法
----
    python tools/cam_probe.py --port COM4 --baud 921600 --secs 20 --save 3
    python tools/cam_probe.py --port COM4 --send-grab      # 顺带测抓拍
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent


def load_parser():
    path = ROOT / "tools" / "serial_log.py"
    spec = importlib.util.spec_from_file_location("fallcare_serial_log", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.FrameParser


def is_jpeg_ok(b: bytes) -> bool:
    """头必须是 SOI，尾必须是 EOI。中间缺字节这两个标记就可能对不上。"""
    return len(b) > 32 and b[:2] == b"\xff\xd8" and b[-2:] == b"\xff\xd9"


def main() -> int:
    ap = argparse.ArgumentParser(description="摄像头链路实测")
    ap.add_argument("-p", "--port", default="COM4")
    ap.add_argument("-b", "--baud", type=int, default=921600)
    ap.add_argument("--secs", type=float, default=20.0, help="收包时长")
    ap.add_argument("--save", type=int, default=0, help="保存前 N 帧预览图")
    ap.add_argument("--out", default="logs/camprobe")
    ap.add_argument("--send-grab", action="store_true", help="中途发一次 GRAB 测抓拍")
    args = ap.parse_args()

    import serial
    FrameParser = load_parser()

    outdir = ROOT / args.out
    outdir.mkdir(parents=True, exist_ok=True)

    ser = serial.Serial()
    ser.port = args.port
    ser.baudrate = args.baud
    ser.timeout = 0.05
    ser.dsrdtr = False
    ser.rtscts = False
    ser.open()

    parser = FrameParser()
    frames = []            # 每帧的 (seq, len, 是否合法, 到达相对秒)
    snaps = []
    bads = 0
    bytes_rx = 0
    first_frame_at = None  # 第一帧成功对齐的时刻
    grab_sent_at = None

    t0 = time.time()
    sys.stderr.write("收包 %s @%d，%.0f 秒...\n" % (args.port, args.baud, args.secs))

    while True:
        now = time.time()
        if now - t0 >= args.secs:
            break

        chunk = ser.read(max(1, ser.in_waiting))
        if chunk:
            bytes_rx += len(chunk)
        for kind, payload in parser.feed(chunk):
            if kind == "FRM":
                seq, body = payload
                if first_frame_at is None:
                    first_frame_at = time.time() - t0
                frames.append((seq, len(body), is_jpeg_ok(body), time.time() - t0))
                if args.save and len(frames) <= args.save:
                    (outdir / ("frm_%04d.jpg" % seq)).write_bytes(body)
            elif kind == "SNP":
                seq, body = payload
                snaps.append((seq, len(body), is_jpeg_ok(body), time.time() - t0))
                (outdir / ("snap_%d.jpg" % seq)).write_bytes(body)
                sys.stderr.write("  抓拍帧到了 seq=%d %d B\n" % (seq, len(body)))
            elif kind == "BAD":
                bads += 1
            elif kind == "HBT":
                sys.stderr.write("  心跳 %s\n" % payload)

        # 抓拍测试：跑到一半时发一次
        if args.send_grab and grab_sent_at is None and (now - t0) > args.secs / 2:
            ser.write(b"GRAB\n")
            grab_sent_at = time.time()
            sys.stderr.write("  -> 已发 GRAB\n")

    ser.close()
    dur = time.time() - t0

    print("=" * 62)
    print("摄像头链路实测报告")
    print("=" * 62)
    print("端口/波特率    : %s @ %d" % (args.port, args.baud))
    print("时长           : %.1f s" % dur)
    print("原始字节       : %d B (%.1f KB/s)" % (bytes_rx, bytes_rx / dur / 1024))
    print("首帧对齐耗时   : %s" %
          ("%.2f s" % first_frame_at if first_frame_at is not None else "从未对齐 ❌"))
    print("-" * 62)
    print("预览帧 FRM     : %d 帧" % len(frames))
    if frames:
        good = sum(1 for f in frames if f[2])
        sizes = [f[1] for f in frames]
        span = frames[-1][3] - frames[0][3]
        fps = (len(frames) - 1) / span if span > 0 else 0.0
        # seq 连续性：两帧 seq 差值大于 1 就是中间丢了
        gaps = 0
        lost = 0
        for a, b in zip(frames, frames[1:]):
            if b[0] > a[0] + 1:
                gaps += 1
                lost += b[0] - a[0] - 1
        print("  平均帧长     : %.0f B (min %d / max %d)"
              % (sum(sizes) / len(sizes), min(sizes), max(sizes)))
        print("  实测 fps     : %.2f  (按首末帧间隔算，不含首帧对齐时间)" % fps)
        print("  JPEG 完整    : %d / %d %s"
              % (good, len(frames), "✅" if good == len(frames) else "⚠ 有残缺帧"))
        print("  seq 断层     : %d 次，累计丢 %d 帧"
              % (gaps, lost))
        print("  带宽占用     : %.0f%% of %d bps"
              % (sum(sizes) / dur * 10 / args.baud * 100, args.baud))
    else:
        print("  ⚠ 一帧都没收到。检查：板子脚本在跑吗？波特率对吗？")
    print("-" * 62)
    print("抓拍帧 SNP     : %d 张" % len(snaps))
    if snaps:
        for seq, n, ok, at in snaps:
            print("  seq=%-4d %6d B %s 于 %.2fs"
                  % (seq, n, "合法" if ok else "残缺 ⚠", at))
        if grab_sent_at:
            print("  抓拍往返     : %.0f ms"
                  % ((snaps[0][3] + t0 - grab_sent_at) * 1000))
    print("坏帧 BAD       : %d（首帧错位会产生一些，之后应趋近 0）" % bads)
    print("解析器错误计数 : %d" % parser.parse_error)

    if args.save and frames:
        print("-" * 62)
        print("已保存 %d 帧到 %s" % (min(args.save, len(frames)), outdir))

    # 结论：给一句人话，不要让人自己从数字里猜
    print("=" * 62)
    if frames and all(f[2] for f in frames):
        print("结论：链路通，帧完整 ✅")
        return 0
    if frames:
        print("结论：链路通，但有残缺帧 ⚠")
        return 1
    print("结论：链路不通 ❌")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
