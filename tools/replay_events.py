#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
replay_events.py —— 无硬件回放器：把合成事件灌进主机侧全链路

为什么要这个东西
----------------
串口没通不等于干不了活。这个工具用真实的帧编码器（edge-k230d/uart_tx.py）
造出字节流，再喂给真实的解析器和真实的入库路径（server/serial_bridge.py 的
Receiver）。也就是说，除了"字节从串口来"这一步之外，其余代码和真机完全一致。

所以：回放能跑通，等于主机侧七成逻辑已经验收；板子一到，只需要把数据源从
replay 切成 live。

用法
----
    python tools/replay_events.py --count 100
    python tools/replay_events.py --count 100 --dups 10     # 混入重传
    python tools/replay_events.py --reset                   # 清库重来
    python tools/replay_events.py --chunk 1                 # 极限半包测试
"""

from __future__ import annotations

import argparse
import importlib.util
import io
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from server import config, db                      # noqa: E402
from server.serial_bridge import Receiver, FrameParser   # noqa: E402


def load_uart_tx():
    path = ROOT / "edge-k230d" / "uart_tx.py"
    spec = importlib.util.spec_from_file_location("fallcare_uart_tx", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeUart:
    def __init__(self):
        self.buf = bytearray()

    def write(self, data):
        self.buf.extend(data)
        return len(data)

    def drain(self):
        data = bytes(self.buf)
        self.buf = bytearray()
        return data


class Clock:
    def __init__(self, start=1000):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, ms):
        self.t += ms


# --------------------------------------------------------------------------
# 造数据
# --------------------------------------------------------------------------
# 每类场景的判据画像。这些数字是"看起来像真的"的合成值，不是实测。
SCENARIOS = [
    ("fall", "confirmed", (0.80, 0.97), (0.62, 0.90), (52, 82), 1, (18, 40)),
    ("fall", "suspected", (0.45, 0.62), (0.40, 0.60), (35, 55), 0, (6, 14)),
    ("presence", "info", (0.90, 0.99), (0.0, 0.15), (0, 18), 0, (1, 5)),
    ("sit", "info", (0.10, 0.30), (0.05, 0.25), (10, 30), 0, (2, 9)),
    ("noise", "info", (0.05, 0.20), (0.0, 0.10), (0, 12), 0, (1, 3)),
]


def _draw_pose(kind: str, seq: int):
    """画一张 320×240 的姿态示意图。**是示意图，不是真人照片**。

    目的只有一个：让回放产生的缩略图是**合法 JPEG**，从而能真正走完多模态复核
    调用。之前用的是「FFD8 头 + 递增字节」，模型直接回 400 unsupported image，
    等于回放链路压根没验到复核这一段（BUG-011）。
    """
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (320, 240), (28, 30, 36))
    d = ImageDraw.Draw(img)
    # 地面线
    d.line([(0, 200), (320, 200)], fill=(70, 74, 84), width=2)
    c = (235, 236, 240)
    rnd = (seq * 37) % 40                 # 位置随 seq 微动，避免全是同一张

    if kind == "fall":                    # 横躺：头在左、躯干水平、腿朝右摊平
        cx, cy = 90 + rnd, 188
        d.ellipse([cx - 16, cy - 34, cx + 16, cy - 2], outline=c, width=3)   # 头
        d.line([(cx + 16, cy - 18), (cx + 92, cy - 14)], fill=c, width=8)    # 躯干（水平）
        d.line([(cx + 20, cy - 18), (cx - 6, cy - 6)], fill=c, width=5)      # 手臂
        d.line([(cx + 92, cy - 14), (cx + 150, cy - 8)], fill=c, width=7)    # 腿
        d.line([(cx + 92, cy - 14), (cx + 146, cy - 20)], fill=c, width=7)
    elif kind == "sit":                   # 坐：髋低、躯干竖直、小腿下垂
        cx, cy = 150 + rnd, 200
        d.ellipse([cx - 14, cy - 120, cx + 14, cy - 92], outline=c, width=3)  # 头
        d.line([(cx, cy - 92), (cx, cy - 46)], fill=c, width=8)               # 躯干
        d.line([(cx, cy - 46), (cx + 44, cy - 46)], fill=c, width=7)          # 大腿
        d.line([(cx + 44, cy - 46), (cx + 46, cy - 2)], fill=c, width=6)      # 小腿
        d.rectangle([cx - 8, cy - 52, cx + 56, cy - 42], fill=(60, 64, 74))   # 椅子
    elif kind == "presence":              # 站立
        cx, cy = 156 + rnd, 200
        d.ellipse([cx - 14, cy - 168, cx + 14, cy - 140], outline=c, width=3)
        d.line([(cx, cy - 140), (cx, cy - 78)], fill=c, width=9)
        d.line([(cx, cy - 78), (cx - 22, cy - 2)], fill=c, width=7)
        d.line([(cx, cy - 78), (cx + 22, cy - 2)], fill=c, width=7)
        d.line([(cx, cy - 128), (cx - 26, cy - 92)], fill=c, width=5)
        d.line([(cx, cy - 128), (cx + 26, cy - 92)], fill=c, width=5)
    else:                                 # noise：只有杂点，没有主体
        import random as _r
        r = _r.Random(seq)
        for _ in range(120):
            x, y = r.randint(0, 319), r.randint(0, 239)
            d.point((x, y), fill=(90 + r.randint(0, 60),) * 3)

    # 左上角打上场景标签，肉眼一眼能认出来源
    d.text((6, 6), "%s #%d" % (kind, seq), fill=(150, 200, 255))
    return img


def fake_jpeg(seq: int, kind: str = "fall", size: int = 0) -> bytes:
    """生成一张合法 JPEG（PIL 可用时）。PIL 缺失则退化为最小合法 1×1 JPEG，
    绝不返回"假头 + 递增字节"——那种东西会让复核接口直接 400。"""
    try:
        import io
        buf = io.BytesIO()
        _draw_pose(kind, seq).save(buf, format="JPEG", quality=72)
        return buf.getvalue()
    except Exception:
        # 1×1 白色 JPEG 的固定字节，任何解码器都认
        import base64
        return base64.b64decode(
            b"/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8U"
            b"HRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA"
            b"/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEA"
            b"AD8AKwA/9k=")



def build_stream(ntx, count: int, dups: int, seed: int = 20261111):
    """返回 (字节流, 期望事件数)。流里已经包含心跳与故意制造的重传。"""
    rng = random.Random(seed)
    uart = FakeUart()
    clock = Clock()
    tx = ntx.UartTx(uart, dev="k230d-01", now_ms=clock, spool_path=None)

    sent_frames = []          # 每一次 write 的字节块，用来制造重传
    event_frames = []         # 只含事件帧，重传只从这里挑，否则会挑到心跳
    unique_events = 0

    for i in range(count):
        kind, stage, score_r, pfall_r, trunk_r, head, frames_r = rng.choice(SCENARIOS)
        seq = tx.send_event(
            {
                "type": kind,
                "stage": stage,
                "score": round(rng.uniform(*score_r), 3),
                "ev": {
                    "p_fall": round(rng.uniform(*pfall_r), 3),
                    "trunk_deg": round(rng.uniform(*trunk_r), 1),
                    "head_below_hip": head,
                    "frames": rng.randint(*frames_r),
                },
                "bbox": [rng.randint(40, 320), rng.randint(20, 200), 180, 420],
                "track": rng.randint(1, 4),
            },
            thumb=fake_jpeg(i + 1, kind),
        )
        unique_events += 1
        piece = uart.drain()
        sent_frames.append(piece)
        event_frames.append(piece)

        if i % 10 == 9:
            tx.send_heartbeat(fps=round(rng.uniform(3.5, 6.2), 1),
                              mem_free=rng.randint(60000, 120000))
            sent_frames.append(uart.drain())

    # 制造重传：从事件帧里挑 dups 条原样再发一遍，模拟 ACK 丢失导致的整帧重发
    for piece in rng.sample(event_frames, min(dups, len(event_frames))):
        sent_frames.append(piece)

    return b"".join(sent_frames), unique_events


def replay(cfg, ntx, count: int, dups: int, chunk: int, reset: bool,
           source: str = "replay", verbose: bool = True):
    conn = db.open_db(cfg.db_path)
    if reset:
        for t in ("events", "verdicts", "alerts", "sessions"):
            conn.execute("DELETE FROM %s" % t)
        conn.commit()

    stream, expected = build_stream(ntx, count, dups)
    sid = db.start_session(conn, "REPLAY", 0, source)
    rec = Receiver(conn, sid, cfg.thumbs_dir, source=source, verbose=verbose)

    parser = FrameParser()
    i = 0
    sizes = [chunk] if chunk > 0 else [7, 13, 37, 1]
    k = 0
    while i < len(stream):
        size = sizes[k % len(sizes)]
        for kind, payload in parser.feed(stream[i:i + size]):
            rec.on_frame(kind, payload)
        i += size
        k += 1

    db.end_session(conn, sid)

    total = db.count_events(conn)
    in_session = db.count_events(conn, sid)
    session_thumbs = len(list(cfg.thumbs_dir.glob("%d_*.jpg" % sid)))
    all_thumbs = len(list(cfg.thumbs_dir.glob("*.jpg")))
    print("-" * 62)
    print("回放字节数  : %d" % len(stream))
    print("切分方式    : %s" % ("固定 %d 字节" % chunk if chunk > 0 else "7/13/37/1 不规则"))
    print("帧统计      : %s" % rec.summary())
    print("解析错误    : %d" % parser.parse_error)
    print("期望唯一事件: %d" % expected)
    print("本次会话入库: %d" % in_session)
    print("库内总条数  : %d" % total)
    print("本会话缩略图: %d 个（目录累计 %d 个，历次留存不清理）" % (session_thumbs, all_thumbs))
    conn.close()

    ok = (in_session == expected and parser.parse_error == 0
          and rec.counts["BAD"] == 0 and session_thumbs == expected)
    print("-" * 62)
    print("验收 %s" % ("通过 ✅" if ok else "未通过 ❌"))
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="无硬件回放器")
    ap.add_argument("--count", type=int, default=100, help="生成多少条唯一事件")
    ap.add_argument("--dups", type=int, default=0, help="额外重发多少条（模拟重传）")
    ap.add_argument("--chunk", type=int, default=0, help="固定切分大小；0 表示不规则切分")
    ap.add_argument("--reset", action="store_true", help="先清空数据库")
    ap.add_argument("-q", "--quiet", action="store_true", help="不打印每条帧")
    ap.add_argument("--db", default=None, help="指定数据库路径，默认用配置里的")
    a = ap.parse_args()

    cfg = config.load()
    cfg.ensure_dirs()
    if a.db:
        cfg.data_dir = Path(a.db).parent
        (cfg.data_dir / "thumbs").mkdir(parents=True, exist_ok=True)

    ntx = load_uart_tx()
    return replay(cfg, ntx, a.count, a.dups, a.chunk, a.reset, verbose=not a.quiet)


if __name__ == "__main__":
    raise SystemExit(main())
