#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
protocol_roundtrip.py —— 端到端协议回环测试（不需要任何硬件）

干什么
----
把 edge-k230d/uart_tx.py 发出的字节流，原样喂给 tools/serial_log.py 里那个
解析器，验证「发出去的」和「收得到的」完全一致。顺带验证三件事：
  1. 半包（数据被切成不规则小片）不丢帧
  2. 没收到 ACK 会重传，重传次数到上限后落盘
  3. 落盘的 spool 文件本身是一段合法帧流，回放能被完整解析

为什么值得先做这件事
----
协议是两块板之间唯一的契约。契约只要在 PC 上验过，接上板子时出问题就只剩
「线接错了」和「波特率不对」两种可能，排查范围从一片模糊缩到两个点。

用法
----
    python tools/protocol_roundtrip.py
    python tools/protocol_roundtrip.py --verbose
"""

import argparse
import importlib.util
import json
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# 目录名带连字符，不能直接 import，只能按文件加载
uart_tx = load_module("uart_tx", ROOT / "edge-k230d" / "uart_tx.py")
serial_log = load_module("serial_log", HERE / "serial_log.py")

FrameParser = serial_log.FrameParser
UartTx = uart_tx.UartTx


class FakeUart(object):
    """假串口：write 攒进缓冲，read 一次取空。"""

    def __init__(self):
        self.tx = bytearray()

    def write(self, data):
        self.tx.extend(data)
        return len(data)

    def read(self, n=None):
        data = bytes(self.tx)
        self.tx = bytearray()
        return data

    def drain(self):
        data = bytes(self.tx)
        self.tx = bytearray()
        return data


class Clock(object):
    """可控时钟，用来精确触发超时，不用真等 800ms。"""

    def __init__(self, start=1000):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, ms):
        self.t += ms


def parse_all(stream, chunk_sizes=(13, 37)):
    """把字节流切成不规则小片喂给解析器，返回 (frames, parse_error)。"""
    parser = FrameParser()
    out = []
    i = 0
    k = 0
    while i < len(stream):
        size = chunk_sizes[k % len(chunk_sizes)]
        for kind, payload in parser.feed(stream[i:i + size]):
            out.append((kind, payload))
        i += size
        k += 1
    return out, parser.parse_error


# --------------------------------------------------------------------------
# 用例
# --------------------------------------------------------------------------
def case_basic(verbose):
    """正常收发：EVT + THB 一次性发出，解析结果与发送参数一致。"""
    uart = FakeUart()
    clock = Clock()
    tx = UartTx(uart, dev="k230d-01", now_ms=clock, spool_path=None)

    thumb = bytes(range(256)) * 6          # 1536 字节假 JPEG
    ev = {"p_fall": 0.71, "trunk_deg": 68.2, "head_below_hip": 1, "frames": 22}
    seq = tx.send_event(
        {"type": "fall", "stage": "confirmed", "score": 0.86,
         "ev": ev, "bbox": [210, 95, 180, 410], "track": 3},
        thumb=thumb,
    )
    stream = uart.drain()
    frames, errs = parse_all(stream)

    kinds = [k for k, _ in frames]
    evt = next(p for k, p in frames if k == "EVT")
    thb = next(p for k, p in frames if k == "THB")

    ok = (
        kinds == ["EVT", "THB"]
        and errs == 0
        and evt["seq"] == seq == 1
        and evt["type"] == "fall"
        and evt["stage"] == "confirmed"
        and abs(evt["score"] - 0.86) < 1e-9
        and evt["ev"] == ev
        and evt["thumb"] == len(thumb)
        and evt["dev"] == "k230d-01"
        and evt["v"] == 1
        and thb[0] == seq
        and thb[1] == thumb
    )
    if verbose:
        print("  帧序列:", kinds)
        print("  EVT:", json.dumps(evt, ensure_ascii=False))
        print("  THB: seq=%d len=%d 字节一致=%s" % (thb[0], len(thb[1]), thb[1] == thumb))
    return ok, "正常收发 EVT+THB，缩略图 %d 字节逐字节一致" % len(thumb)


def case_fragmented(verbose):
    """极限半包：整条流按 1 字节切片，模拟最恶劣的串口碎片化。"""
    uart = FakeUart()
    clock = Clock()
    tx = UartTx(uart, dev="k230d-01", now_ms=clock, spool_path=None)

    thumb = bytes([0xFF, 0xD8]) + bytes(range(200)) + bytes([0xFF, 0xD9])
    tx.send_event({"type": "presence", "stage": "info", "score": 0.99}, thumb=thumb)
    tx.send_heartbeat(fps=4.8, mem_free=91234)

    stream = uart.drain()
    frames, errs = parse_all(stream, chunk_sizes=(1,))
    kinds = [k for k, _ in frames]
    ok = kinds == ["EVT", "THB", "HBT"] and errs == 0
    if verbose:
        print("  逐字节喂入 %d 字节，解析出 %s" % (len(stream), kinds))
    return ok, "按 1 字节切片喂入，%d 字节无丢帧无错解析" % len(stream)


def case_retransmit(verbose):
    """没 ACK 就重传，重传次数正好等于 max_retry。"""
    uart = FakeUart()
    clock = Clock()
    tx = UartTx(uart, dev="k230d-01", now_ms=clock,
                ack_timeout_ms=800, max_retry=3, spool_path=None)

    tx.send_event({"type": "fall", "stage": "suspected", "score": 0.42})
    first = uart.drain()
    assert tx.pending_count() == 1

    # 每次推进到刚好超时
    resent_bytes = []
    for _ in range(3):
        clock.advance(800)
        tx.tick()
        resent_bytes.append(uart.drain())

    # 第 4 次超时应该放弃并落盘（这里 spool_path=None，只统计 timeout）
    clock.advance(800)
    tx.tick()

    ok = (
        tx.stats["resent"] == 3
        and tx.stats["timeout"] == 1
        and tx.pending_count() == 0
        and all(b == first for b in resent_bytes)     # 重发的字节与首发一致
        and len(first) > 0
    )
    if verbose:
        print("  首发 %d 字节，重发 %d 次均与首发一致" % (len(first), tx.stats["resent"]))
        print("  统计:", tx.summary())
    return ok, "重传 3 次后放弃，重发字节与首发完全一致"


def case_ack_clears(verbose):
    """收到 ACK 后不再重传。"""
    uart = FakeUart()
    clock = Clock()
    tx = UartTx(uart, dev="k230d-01", now_ms=clock,
                ack_timeout_ms=800, max_retry=3, spool_path=None)

    seq = tx.send_event({"type": "fall", "stage": "confirmed", "score": 0.9})
    uart.drain()

    # ACK 混在别的噪声里到达，且分两半（半包）
    tx.feed_rx(b"some junk\nAC")
    tx.feed_rx(b"K %d\n" % seq)

    clock.advance(5000)
    tx.tick()
    resent = uart.drain()

    ok = (tx.pending_count() == 0 and tx.stats["acked"] == 1
          and tx.stats["resent"] == 0 and resent == b"")
    if verbose:
        print("  ACK 半包到达后 pending=%d" % tx.pending_count())
    return ok, "ACK 分两半到达也能正确清除待确认，之后不再重传"


def case_spool(verbose):
    """重传耗尽的帧落盘，且 spool 文件回放能被完整解析。"""
    tmpdir = Path(tempfile.mkdtemp(prefix="spool_"))
    spool = tmpdir / "events.spool"
    try:
        uart = FakeUart()
        clock = Clock()
        tx = UartTx(uart, dev="k230d-01", now_ms=clock,
                    ack_timeout_ms=800, max_retry=2, spool_path=str(spool))

        thumb = bytes(range(128)) * 3
        tx.send_event({"type": "fall", "stage": "confirmed", "score": 0.77}, thumb=thumb)
        uart.drain()

        for _ in range(2):          # 两次重传
            clock.advance(800)
            tx.tick()
            uart.drain()
        clock.advance(800)          # 第三次超时 -> 落盘
        tx.tick()

        raw = spool.read_bytes() if spool.exists() else b""
        frames, errs = parse_all(raw)
        kinds = [k for k, _ in frames]
        evt = next((p for k, p in frames if k == "EVT"), None)
        thb = next((p for k, p in frames if k == "THB"), None)

        ok = (
            tx.stats["spooled"] == 1
            and tx.stats["timeout"] == 1
            and kinds == ["EVT", "THB"]
            and errs == 0
            and evt is not None and evt["type"] == "fall"
            and thb is not None and thb[1] == thumb
        )
        if verbose:
            print("  spool 大小 %d 字节，回放解析出 %s" % (len(raw), kinds))
        return ok, "落盘 %d 字节，spool 回放解析出完整 EVT+THB" % len(raw)
    finally:
        for f in tmpdir.glob("*"):
            f.unlink()
        tmpdir.rmdir()


def case_seq_monotonic(verbose):
    """seq 逐条递增，且与 THB 头里的 seq 对齐。"""
    uart = FakeUart()
    clock = Clock()
    tx = UartTx(uart, dev="k230d-01", now_ms=clock, spool_path=None)

    seqs = []
    for i in range(5):
        seqs.append(tx.send_event({"type": "presence", "stage": "info",
                                   "score": 0.5}, thumb=bytes([i]) * 32))
    stream = uart.drain()
    frames, errs = parse_all(stream)

    evt_seqs = [p["seq"] for k, p in frames if k == "EVT"]
    thb_seqs = [p[0] for k, p in frames if k == "THB"]
    ok = (seqs == [1, 2, 3, 4, 5] and evt_seqs == seqs
          and thb_seqs == seqs and errs == 0)
    if verbose:
        print("  发送 seq=%s，解析 EVT seq=%s，THB seq=%s" % (seqs, evt_seqs, thb_seqs))
    return ok, "5 条事件 seq 连续递增，EVT 与 THB 头的 seq 一一对齐"


# --------------------------------------------------------------------------
CASES = [
    ("基本收发", case_basic),
    ("碎片半包", case_fragmented),
    ("超时重传", case_retransmit),
    ("ACK 清除", case_ack_clears),
    ("落盘回放", case_spool),
    ("seq 递增", case_seq_monotonic),
]


def main():
    ap = argparse.ArgumentParser(description="端侧发送器与 PC 解析器的协议回环测试")
    ap.add_argument("-v", "--verbose", action="store_true", help="打印每条用例的细节")
    args = ap.parse_args()

    print("=" * 66)
    print("协议回环测试：edge-k230d/uart_tx.py  ->  tools/serial_log.py")
    print("=" * 66)

    passed = 0
    for name, fn in CASES:
        try:
            ok, detail = fn(args.verbose)
        except Exception as e:
            ok, detail = False, "抛异常: %s: %s" % (type(e).__name__, e)
        print(("[PASS] " if ok else "[FAIL] ") + name.ljust(10) + detail)
        if ok:
            passed += 1

    print("-" * 66)
    print("%d/%d 通过" % (passed, len(CASES)))
    return 0 if passed == len(CASES) else 1


if __name__ == "__main__":
    raise SystemExit(main())
