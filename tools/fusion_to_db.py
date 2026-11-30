#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fusion_to_db.py —— 端侧判定 → 主机入库 的接缝验证（不碰串口）

为什么需要这个
--------------
`fall_fusion.py` 产出的事件字典，和 `db.insert_event()` 期望的结构，是两张嘴。
中间隔着 UART 帧编码（uart_tx.py）、解析（serial_log.FrameParser）、入库三层，
任何一层字段对不上，最终现象都是"库里某列全是 NULL"，而且不会报错。

这个脚本把中间三层**用内存直接串起来**，只留最后一层走真库：
    FallJudge.feed() → 事件 dict → db.insert_event() → 查回来核对字段
等真串口通了，只把"内存直传"换成"uart_tx + serial_bridge"，其余不变。

用法
----
    python tools/fusion_to_db.py                  # 写正式库
    python tools/fusion_to_db.py --dry            # 只打印，不入库
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server import config, db          # noqa: E402


def load_fusion():
    """edge-k230d 目录名带连字符，不能当包 import，只能按路径加载。"""
    p = ROOT / "edge-k230d" / "fall_fusion.py"
    spec = importlib.util.spec_from_file_location("fall_fusion", str(p))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="不入库，只打印事件")
    a = ap.parse_args()

    ff = load_fusion()
    judge = ff.FallJudge()

    # 跑一段"站立 → 跌倒 → 躺一会儿"，收集所有事件
    seq = ff.make_seq(ff.FALLEN, 40, 8)
    events = []
    for i, (k, p) in enumerate(seq):
        e = judge.feed(k, p, now_ms=db.now_ms() + i * 33, track=1)
        if e:
            e["seq"] = 1000 + i
            e["dev"] = "K230D-SIM"
            e["thumb"] = 0
            events.append(e)

    print("=" * 74)
    print("端侧判定产出 %d 条事件：" % len(events))
    print("=" * 74)
    for e in events:
        ev = e["ev"]
        print("  seq=%-5d stage=%-10s score=%.3f  p_fall=%.2f trunk=%s° leg_ext=%s frames=%d"
              % (e["seq"], e["stage"], e["score"], ev["p_fall"],
                 ev["trunk_deg"], ev["leg_ext"], ev["frames"]))
    print("-" * 74)

    if a.dry:
        print("--dry：不入库。")
        return 0

    c = config.load()
    c.ensure_dirs()
    conn = db.open_db(c.db_path)
    sid = db.start_session(conn, "MEMORY-SIM", 0, "edge-sim")
    ids = []
    for e in events:
        ok, eid = db.insert_event(conn, sid, e, source="edge-sim")
        ids.append((e["seq"], ok, eid))
    db.end_session(conn, sid)

    print("入库结果（会话 #%d）：" % sid)
    for seq, ok, eid in ids:
        print("  seq=%-5d %s id=%s" % (seq, "新增" if ok else "重复被忽略", eid))

    # 把关键列查回来，逐字段核对——这一步才是真正防"静默 NULL"的地方
    print("-" * 74)
    print("回查字段（只查最关键的五列）：")
    bad = 0
    for seq, ok, eid in ids:
        r = conn.execute(
            "SELECT seq, type, stage, score, p_fall, trunk_deg, leg_ext, frames "
            "FROM events WHERE id=?", (eid,)).fetchone()
        miss = [k for k in ("type", "stage", "score", "p_fall", "leg_ext") if r[k] is None]
        flag = "OK" if not miss else "缺列：" + ",".join(miss)
        if miss:
            bad += 1
        print("  id=%-4s seq=%-5s %-12s %-10s score=%-6s p_fall=%-6s trunk=%-6s leg_ext=%-6s frames=%-4s %s"
              % (r["seq"], r["seq"], r["type"], r["stage"], r["score"],
                 r["p_fall"], r["trunk_deg"], r["leg_ext"], r["frames"], flag))

    print("-" * 74)
    print("字段完整 %d / %d" % (len(ids) - bad, len(ids)))
    print("提示：leg_ext 为 NULL 说明库里没这一列，跑一下 server/db.py 的 _migrate（open_db 会自动执行）。")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
