#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
serial_log.py —— K230D / ESP32 串口事件收包与存盘工具

用途
----
把 K230D 通过 UART 发来的 EVT / THB / HBT 帧解析成人类可读的日志，
同时把原始字节流、事件 JSONL、缩略图 JPEG 分三份落盘，方便事后复盘。

对应协议：docs 里《端云协同家庭系统-技术方案》第四节
  EVT {"v":1,"seq":1024,...}\n      事件帧（JSON）
  THB 1024 1180\n<1180 字节二进制>    缩略图帧（紧跟 EVT，挂在事件上）
  FRM 88 8382\n<8382 字节二进制>      预览帧（连续流，不挂任何事件）
  SNP 3 41260\n<41260 字节二进制>    抓拍帧（主机发了 GRAB，板子回一张高清）
  ACK 1024\n                         确认帧（反向）
  HBT {...}\n                        心跳帧

为什么预览帧要单独一种类型
--------------------------
THB 的语义是"某个事件的证据图"，解析器要靠 seq 找回对应的 event_id。
实时预览是连续流，没有事件、没有 seq 归属，硬塞进 THB 只会让
Receiver 每帧都记一次"找不到对应事件"。语义分开，账才对得上。

用法
----
  列出串口:      python serial_log.py --list
  收包:          python serial_log.py --port COM5 --baud 921600
  收包并自动 ACK: python serial_log.py -p COM5 --ack
  无硬件自测:     python serial_log.py --self-test

输出目录结构（默认 ./logs）：
  logs/raw_YYYYmmdd_HHMMSS.bin    原始字节流，出问题就靠它复现
  logs/events_YYYYmmdd_HHMMSS.jsonl 解析后的事件，一行一条
  logs/thumbs/seq_1024.jpg        缩略图

注意
----
1. 这个脚本跑在 PC 上（iot 环境），不是跑在板子上。
2. CanMV IDE 连着板子时会独占 COM 口，用本脚本前先断开 IDE 连接。
3. 需要 pyserial：pip install pyserial
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

# 中文 Windows 控制台默认 GBK，改成 UTF-8 防止乱码豆腐块
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass


# --------------------------------------------------------------------------
# 帧解析器
# --------------------------------------------------------------------------
class FrameParser:
    """把字节流切成 (kind, payload) 序列。

    设计要点：THB/FRM/SNP 都是「文本头 + 定长二进制」，所以解析器必须有状态，
    不能简单按行切。半包（一行没读完、或二进制体没收够）要留在缓冲区等下一批数据。

    二进制体的读取是定长的，因此 JPEG 里出现 0x0A（换行）也不会把帧切坏——
    这一点是刻意保证的，别改成"找换行"。
    """

    #: 二进制体的合法长度区间。声明值离谱就当坏帧，免得死等一个永远收不满的长度。
    MIN_BODY = 64
    MAX_BODY = 4 * 1024 * 1024

    #: 三种二进制帧。前两种带 seq（要能追溯），FRM 的 seq 只是单调计数。
    BINARY_KINDS = ("THB", "FRM", "SNP")

    def __init__(self) -> None:
        self.buf = bytearray()
        self._pending_thumb = 0     # 待读取的二进制体字节数
        self._pending_seq = 0
        self._pending_kind = ""     # THB / FRM / SNP
        self.parse_error = 0
        self.rescued = 0            # 靠 _rescue 救回来的错位次数

    def feed(self, data: bytes):
        """喂入新数据，逐条 yield (kind, payload)。

        kind 取值：EVT / HBT / ACK / THB / FRM / SNP / BAD
        EVT/HBT -> dict；ACK -> int(seq)；THB/FRM/SNP -> (seq, bytes)；BAD -> 原文
        """
        self.buf.extend(data)

        while True:
            # 情形一：正在等二进制体
            if self._pending_thumb > 0:
                if len(self.buf) < self._pending_thumb:
                    return  # 还没收够，等下一批
                body = bytes(self.buf[: self._pending_thumb])
                del self.buf[: self._pending_thumb]
                seq = self._pending_seq
                kind = self._pending_kind or "THB"
                self._pending_thumb = 0
                self._pending_seq = 0
                self._pending_kind = ""
                yield (kind, (seq, body))
                continue

            # 情形二：找一行
            idx = self.buf.find(b"\n")
            if idx < 0:
                # 没有换行：防止垃圾数据把缓冲区撑爆
                if len(self.buf) > 64 * 1024:
                    self.parse_error += 1
                    self.buf.clear()
                return

            line = bytes(self.buf[:idx])
            del self.buf[: idx + 1]
            if line.endswith(b"\r"):
                line = line[:-1]
            if not line:
                continue

            text = line.decode("utf-8", errors="replace")

            if text.startswith("EVT "):
                yield self._json_frame("EVT", text[4:])
            elif text.startswith("HBT "):
                yield self._json_frame("HBT", text[4:])
            elif text.startswith("ACK "):
                body = text[4:].strip()
                if body.isdigit():
                    yield ("ACK", int(body))
                elif body.startswith("LIVE"):
                    # ACK LIVE 1 / ACK LIVE 0 是端侧对 LIVE1/LIVE0 的应答，
                    # 表示"推流开关已生效"，不是帧确认。原实现 int("LIVE 1")
                    # 抛 ValueError 归 BAD，让 bad_count 虚高，排查链路质量时
                    # 会误判成丢包。单独记为 ACKLIVE，不计入 BAD。
                    yield ("ACKLIVE", body)
                else:
                    self.parse_error += 1
                    yield ("BAD", text)
            elif text[:4] in ("THB ", "FRM ", "SNP "):
                bad = self._binary_header(text)
                if bad is not None:
                    yield bad
            else:
                # 错位自愈：帧头可能被埋在上一帧的二进制尾巴里（见 _rescue 说明）
                if self._rescue(line):
                    continue
                self.parse_error += 1
                yield ("BAD", text)

    def _binary_header(self, text: str):
        """解析 `KIND <seq> <len>` 头，登记待读长度。

        成功时返回 None（头部本身不算一帧，载荷收满后才会 yield 出去）；
        失败时返回 ("BAD", 原因) 交给调用方 yield。
        零长度和离谱长度都当坏帧——否则会死等一个永远收不满的体。
        """
        kind, rest = text[:3], text[4:]
        parts = rest.split()
        ok = len(parts) == 2 and all(p.isdigit() for p in parts)
        if not ok:
            self.parse_error += 1
            return ("BAD", text)

        seq, n = int(parts[0]), int(parts[1])
        if n == 0:
            return ("BAD", text + " （长度为 0）")
        if n < self.MIN_BODY or n > self.MAX_BODY:
            self.parse_error += 1
            return ("BAD", "%s 长度 %d 超出合理区间 [%d, %d]"
                          % (kind, n, self.MIN_BODY, self.MAX_BODY))

        self._pending_kind = kind
        self._pending_seq = seq
        self._pending_thumb = n
        return None


    def _rescue(self, line: bytes) -> bool:
        """错位自愈：从这一行里找个帧头，把尾巴接回缓冲区。

        为什么会有「帧头埋在垃圾行里」这种事
        ------------------------------------
        板子发的是 `FRM <seq> <len>\\n<jpeg>`，一个 JPEG 结束后**直接**跟下一个
        `FRM`，中间没有换行。所以半路接入时，按换行切出来的第一行长这样：

            b'...\\x9f\\xff\\xd9FRM 53 8440'

        以 JPEG 字节开头，`text[:4]` 当然不是 "FRM "，直接判坏帧丢掉——帧头就
        这么被吞了。之后每一行都是同样的形状，于是**永远对不齐**。

        这里从行尾往回想找帧头，找到就把「帧头 + 补回的换行」塞回缓冲区头部，
        下一轮循环就能正常解析。补换行是因为切行时把那个 \\n 吃掉了。

        返回 True 表示已自愈（这行不用再当坏帧报）。
        """
        best = -1
        hit = b""
        for h in (b"FRM ", b"SNP ", b"THB "):
            p = line.rfind(h)
            if p > best:
                best, hit = p, h
        # best <= 0 说明帧头就在行首（正常路径已经处理过了）或者压根没有
        if best <= 0:
            return False

        tail = line[best:]
        # 帧头后面必须跟两个数字，否则更可能是 JPEG 里凑巧出现的三个字节
        parts = tail[len(hit):].split()
        if len(parts) != 2 or not all(p.isdigit() for p in parts):
            return False

        self.buf = bytearray(tail + b"\n") + self.buf
        self.rescued = getattr(self, "rescued", 0) + 1
        return True

    @staticmethod
    def _json_frame(kind: str, body: str):
        try:
            return (kind, json.loads(body))
        except json.JSONDecodeError:
            return ("BAD", f"{kind} 非法 JSON: {body[:120]}")


# --------------------------------------------------------------------------
# 输出与落盘
# --------------------------------------------------------------------------
class Recorder:
    def __init__(self, outdir: Path) -> None:
        outdir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.raw_path = outdir / f"raw_{stamp}.bin"
        self.evt_path = outdir / f"events_{stamp}.jsonl"
        self.thumb_dir = outdir / "thumbs"
        self.thumb_dir.mkdir(exist_ok=True)
        self._raw = open(self.raw_path, "wb")
        self._evt = open(self.evt_path, "a", encoding="utf-8")
        self.counts = {"EVT": 0, "THB": 0, "HBT": 0, "ACK": 0, "ACKLIVE": 0,
                       "BAD": 0, "FRM": 0, "SNP": 0}
        self.seen_seq: set[int] = set()
        self.dups = 0
        self._frm_bytes = 0
        # 预览帧默认不落盘（11 fps 跑一小时就是 3 万张图），调试时命令行开 --save-frames
        self.save_frames = False

    def write_raw(self, data: bytes) -> None:
        self._raw.write(data)
        self._raw.flush()

    def on_frame(self, kind: str, payload) -> None:
        self.counts[kind] = self.counts.get(kind, 0) + 1
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]

        if kind == "EVT":
            seq = payload.get("seq")
            dup = seq in self.seen_seq
            if dup:
                self.dups += 1
            else:
                self.seen_seq.add(seq)
            self._evt.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self._evt.flush()
            mark = " [重复]" if dup else ""
            print(
                f"[{ts}] EVT  seq={seq} type={payload.get('type')} "
                f"stage={payload.get('stage')} score={payload.get('score')}{mark}"
            )
            ev = payload.get("ev") or {}
            if ev:
                print(f"         判据 {ev}")
            if payload.get("thumb"):
                print(f"         缩略图 {payload['thumb']} B 待接收")

        elif kind == "THB":
            seq, body = payload
            path = self.thumb_dir / f"seq_{seq}.jpg"
            path.write_bytes(body)
            print(f"[{ts}] THB  seq={seq} {len(body)} B -> {path.name}")

        elif kind == "FRM":
            # 预览帧按秒刷屏没意义，每 30 帧报一行；需要留档用 --save-frames
            seq, body = payload
            self._frm_bytes += len(body)
            if self.counts["FRM"] % 30 == 1:
                avg = self._frm_bytes / self.counts["FRM"]
                print(f"[{ts}] FRM  seq={seq} {len(body)} B (均 {avg:.0f} B/帧)")
            if getattr(self, "save_frames", False):
                self.thumb_dir.mkdir(exist_ok=True)
                (self.thumb_dir / f"frm_{seq:06d}.jpg").write_bytes(body)

        elif kind == "SNP":
            seq, body = payload
            path = self.thumb_dir / f"snap_{seq}.jpg"
            path.write_bytes(body)
            print(f"[{ts}] SNP  seq={seq} {len(body)} B -> {path.name}")

        elif kind == "HBT":
            print(
                f"[{ts}] HBT  fps={payload.get('fps')} "
                f"mem_free={payload.get('mem_free')} dev={payload.get('dev')}"
            )

        elif kind == "ACK":
            print(f"[{ts}] ACK  seq={payload}")

        elif kind == "ACKLIVE":
            # 推流开关应答（ACK LIVE 1 / ACK LIVE 0），不是帧确认，单独一行
            print(f"[{ts}] ACKLIVE  推流开关 {payload}")

        else:
            print(f"[{ts}] 无法解析: {payload}")

    def close(self) -> None:
        self._raw.close()
        self._evt.close()

    def summary(self) -> str:
        base = (
            f"EVT={self.counts['EVT']} THB={self.counts['THB']} "
            f"HBT={self.counts['HBT']} ACK={self.counts['ACK']} "
            f"ACKLIVE={self.counts['ACKLIVE']} "
            f"FRM={self.counts['FRM']} SNP={self.counts['SNP']} "
            f"BAD={self.counts['BAD']} 重复={self.dups}"
        )
        return base


# --------------------------------------------------------------------------
# 串口收包主循环
# --------------------------------------------------------------------------
def run_serial(port: str, baud: int, outdir: Path, auto_ack: bool,
               save_frames: bool = False) -> None:
    try:
        import serial  # pyserial
    except ImportError:
        print("缺少 pyserial，先执行：pip install pyserial")
        return

    parser = FrameParser()
    rec = Recorder(outdir)
    rec.save_frames = save_frames

    print(f"打开 {port} @ {baud} 8N1，Ctrl+C 结束")
    print(f"原始流 -> {rec.raw_path}")
    print(f"事件流 -> {rec.evt_path}")
    print("-" * 66)

    ser = serial.Serial(port, baud, timeout=0.2)
    t0 = time.time()
    try:
        while True:
            chunk = ser.read(4096)
            if not chunk:
                continue
            rec.write_raw(chunk)
            for kind, payload in parser.feed(chunk):
                rec.on_frame(kind, payload)
                if kind == "EVT" and auto_ack:
                    seq = payload.get("seq")
                    if seq is not None:
                        ser.write(f"ACK {seq}\n".encode())
    except KeyboardInterrupt:
        print("\n--- 中断 ---")
    finally:
        ser.close()
        rec.close()
        dur = time.time() - t0
        print(f"时长 {dur:.1f}s | {rec.summary()} | 解析错误 {parser.parse_error}")


# --------------------------------------------------------------------------
# 无硬件自测：造一段带半包、带重复 seq、带缩略图的字节流喂给解析器
# --------------------------------------------------------------------------
def self_test() -> int:
    fake_thumb = bytes(range(256)) * 4  # 1024 字节假 JPEG
    # 预览帧故意塞进大量 0x0A（换行）——定长读取不该被它切断
    fake_frm = b"\xff\xd8" + b"\x0a" * 300 + b"\xff\xd9"
    fake_snap = b"\xff\xd8" + bytes(range(200)) + b"\xff\xd9"
    evt1 = {
        "v": 1, "seq": 1024, "dev": "k230d-01", "ts": 1762732800123,
        "type": "fall", "stage": "confirmed", "score": 0.86,
        "ev": {"p_fall": 0.71, "trunk_deg": 68.2, "head_below_hip": 1, "frames": 22},
        "bbox": [210, 95, 180, 410], "track": 3, "thumb": len(fake_thumb),
    }
    stream = (
        f"EVT {json.dumps(evt1)}\n".encode()
        + f"THB 1024 {len(fake_thumb)}\n".encode()
        + fake_thumb
        + f"ACK 1024\n".encode()
        + b"HBT {\"dev\":\"k230d-01\",\"ts\":1,\"fps\":4.8,\"mem_free\":91234}\n"
        + f"FRM 7 {len(fake_frm)}\n".encode()
        + fake_frm
        + f"SNP 3 {len(fake_snap)}\n".encode()
        + fake_snap
        + b"FRM 8 99999999\n"          # 声明长度离谱，必须判坏帧而不是死等
        + b"FRM 9 0\n"                  # 零长度，同样是坏帧
        + b"ACK LIVE 1\n"               # 推流开关应答，必须记 ACKLIVE 而不是坏帧
        + b"garbage line nobody knows\n"
    )

    # 故意切成不规则小片，模拟串口半包
    pieces, i, step = [], 0, 37
    while i < len(stream):
        pieces.append(stream[i : i + step])
        i += step
        step = 37 if step == 13 else 13

    out = Path("logs/_selftest")
    if out.exists():
        for f in out.rglob("*"):
            if f.is_file():
                f.unlink()
    parser = FrameParser()
    rec = Recorder(out)
    for p in pieces:
        for kind, payload in parser.feed(p):
            rec.on_frame(kind, payload)
    rec.close()

    # ---- 错位用例：帧头被埋在上一帧二进制尾巴后面，中间没有换行 ----
    # 这正是真机上"半路接入串口"时遇到的形状，也是以前永远对不齐的根因
    misaligned = (b"\x11\x22\x33\x44" + b"FRM 42 302\n"
                  + b"\xff\xd8" + b"\x0a" * 298 + b"\xff\xd9")
    p2 = FrameParser()
    kinds2 = [k for k, _ in p2.feed(misaligned)]
    ok2 = ("FRM" in kinds2) and p2.rescued >= 1

    thumbs = out / "thumbs"
    checks = [
        ("EVT", rec.counts["EVT"], 1),
        ("THB", rec.counts["THB"], 1),
        ("ACK", rec.counts["ACK"], 1),
        ("HBT", rec.counts["HBT"], 1),
        ("FRM", rec.counts["FRM"], 1),
        ("SNP", rec.counts["SNP"], 1),
        # ACK LIVE 1 是开关应答，不能被 int() 抛异常后当成坏帧（BUG 修复回归）
        ("ACKLIVE", rec.counts["ACKLIVE"], 1),
        # 超长声明 + 零长度 + 垃圾行 = 3 条坏帧
        ("BAD", rec.counts["BAD"], 3),
    ]
    ok = all(got == want for _, got, want in checks)
    # 序列化后逐项复核：定长读取有没有被 JPEG 里的 0x0A 切断
    if (thumbs / "seq_1024.jpg").exists():
        ok = ok and (thumbs / "seq_1024.jpg").stat().st_size == len(fake_thumb)
    else:
        ok = False
    snap = thumbs / "snap_3.jpg"
    if snap.exists():
        ok = ok and snap.read_bytes() == fake_snap
    else:
        ok = False

    ok = ok and ok2
    print("-" * 66)
    for name, got, want in checks:
        print(f"  {name:<4} 实收={got} 期望={want} {'OK' if got == want else '✗'}")
    print(f"  错位自愈: rescued={p2.rescued} 解析出={kinds2} "
          f"{'OK' if ok2 else '✗'}")
    print(rec.summary())
    print("自测通过 ✅" if ok else "自测失败 ❌")
    return 0 if ok else 1


# --------------------------------------------------------------------------
def list_ports() -> None:
    try:
        from serial.tools import list_ports as lp
    except ImportError:
        print("缺少 pyserial，先执行：pip install pyserial")
        return
    ports = list(lp.comports())
    if not ports:
        print("没有发现任何串口。检查：①数据线是否支持传数据 ②驱动是否装了")
        return
    print(f"{'端口':<10}{'描述':<45}{'硬件ID'}")
    print("-" * 90)
    for p in ports:
        print(f"{p.device:<10}{(p.description or ''):<45}{p.hwid}")


def main() -> int:
    ap = argparse.ArgumentParser(description="K230D/ESP32 串口事件收包工具")
    ap.add_argument("-p", "--port", help="串口名，如 COM5")
    ap.add_argument("-b", "--baud", type=int, default=921600, help="波特率，默认 921600")
    ap.add_argument("-o", "--out", default="logs", help="输出目录，默认 ./logs")
    ap.add_argument("--ack", action="store_true", help="收到 EVT 自动回 ACK（对测板子时用）")
    ap.add_argument("--save-frames", action="store_true",
                    help="把预览帧 FRM 也落盘（默认只计数，否则一小时三万张图）")
    ap.add_argument("--list", action="store_true", help="列出可用串口")
    ap.add_argument("--self-test", action="store_true", help="用模拟数据自测解析器")
    args = ap.parse_args()

    if args.list:
        list_ports()
        return 0
    if args.self_test:
        return self_test()
    if not args.port:
        ap.print_help()
        print("\n提示：先 --list 看端口，再用 --port COMx 收包")
        return 2
    run_serial(args.port, args.baud, Path(args.out), args.ack, args.save_frames)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
