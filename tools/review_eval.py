#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""云端复核精度评估：拿 C1 的人工标注集，算 review.py 的混淆矩阵。

为什么需要这个工具（2026-12-01 夜新增）：
    review.py 的 prompt 是"云端兜底"的全部智商。它写歪一句，整个降噪链路就废：
      - 判太松 → 真摔被降成 L1（ev1270 那样只剩脚的画面）
      - 判太严 → 躺沙发被抬成 L2（85% 的误报来源）
    而 prompt 改动的影响面**从来没人量过**。改一句"位置优先于变化"，
    可能修好 ev2160，同时把 85 条躺家具全判成 fall —— 这种事必须用数字看，
    不能靠抽查两三条的感觉。

数据来源：data/labels_done.csv（C1 产物，100 条 AI 初标待人工复核）
    real_fall        5 条   真摔 → 期望 verdict=fall
    lie_on_furniture 85 条  躺家具 → 期望 verdict=not_fall
    lie_on_floor     1 条   躺地面又自己坐起 → 单独看，不进分母
    sit/bend/other   9 条   其它误报形态 → 期望 not_fall

用法：
    python -u tools/review_eval.py                  # 全部有图样本
    python -u tools/review_eval.py --limit 10       # 每类最多 10 条（省 token）
    python -u tools/review_eval.py --labels real_fall,lie_on_furniture --verbose

安全：只调 review_frames，**不写 verdicts 表、不碰 alerts**，纯读。
"""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server import config, review        # noqa: E402


def load_labels(path: Path) -> list[dict]:
    if not path.exists():
        print("[!] 找不到 %s —— 先跑 tools/build_label_set.py" % path)
        return []
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def thumb_ok(conn, eid: int) -> bool:
    r = conn.execute("SELECT thumb_path FROM events WHERE id=?", (eid,)).fetchone()
    if not r or not r[0]:
        return False
    return (ROOT / "data" / "thumbs" / Path(r[0]).name).exists()


def review_one(conn, cfg, eid: int) -> dict | None:
    ev = conn.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
    if not ev:
        return None
    ev = dict(ev)
    try:
        names = json.loads(ev.get("frames_json") or "[]")
        ts = json.loads(ev.get("frames_ts") or "[]")
    except Exception:
        names, ts = [], []
    frames = review.load_event_frames(names, ts, cfg.thumbs_dir)
    if not frames:
        return {"id": eid, "error": "读不到帧"}
    ctx = {"stage": ev.get("stage"), "score": ev.get("score"),
           "trunk_deg": ev.get("trunk_deg")}
    try:
        return review.review_frames(frames, ctx=ctx, cfg=cfg)
    except Exception as e:
        return {"id": eid, "error": "%s: %s" % (type(e).__name__, str(e)[:80])}


def main() -> int:
    ap = argparse.ArgumentParser(description="云端复核精度评估（不写库）")
    ap.add_argument("--labels", default="real_fall,lie_on_furniture,lie_on_floor,sit,bend,other",
                    help="要评估的标签，逗号分隔")
    ap.add_argument("--limit", type=int, default=0, help="每个标签最多取几条（0=全部）")
    ap.add_argument("--verbose", action="store_true", help="逐条打印")
    ap.add_argument("--csv", help="把逐条结果写成 csv")
    a = ap.parse_args()

    cfg = config.load()
    conn = sqlite3.connect(str(cfg.db_path))
    conn.row_factory = sqlite3.Row
    rows = load_labels(ROOT / "data" / "labels_done.csv")
    want = [s.strip() for s in a.labels.split(",") if s.strip()]

    picks: list[tuple[str, int]] = []
    for lab in want:
        ids = [int(r["event_id"]) for r in rows
               if r.get("label") == lab and thumb_ok(conn, int(r["event_id"]))]
        if a.limit:
            ids = ids[:a.limit]
        picks += [(lab, i) for i in ids]

    if not picks:
        print("[!] 没有可用样本（标注集为空，或抓拍图缺失）")
        return 1

    print("[样本] %d 条：%s" % (len(picks), dict(Counter(l for l, _ in picks))))
    print("[模型] %s @ %s" % (cfg.llm_model, cfg.llm_base_url))
    print()

    out = []
    for n, (lab, eid) in enumerate(picks, 1):
        r = review_one(conn, cfg, eid)
        if not r or r.get("error"):
            out.append({"label": lab, "id": eid, "verdict": "error",
                        "conf": 0, "visible": None,
                        "reason": (r or {}).get("error", "无返回")})
            print("  [%d/%d] %-17s ev%-5d ERROR %s"
                  % (n, len(picks), lab, eid, (r or {}).get("error")))
            continue
        row = {"label": lab, "id": eid, "verdict": r.get("verdict"),
               "conf": r.get("confidence"), "visible": r.get("visible"),
               "reason": r.get("reason")}
        out.append(row)
        print("  [%d/%d] %-17s ev%-5d → %-8s %.2f visible=%-7s %s"
              % (n, len(picks), lab, eid, row["verdict"],
                 float(row["conf"] or 0), row["visible"], (row["reason"] or "")[:26]))

    # ---- 混淆矩阵 ----
    print()
    print("=" * 72)
    print("%-19s %5s %8s %8s %8s" % ("标签", "n", "fall", "not_fall", "其它"))
    print("-" * 72)
    stat = {}
    for lab in want:
        g = [r for r in out if r["label"] == lab and r["verdict"] != "error"]
        if not g:
            continue
        c = Counter(r["verdict"] for r in g)
        stat[lab] = (g, c)
        print("%-19s %5d %8d %8d %8d"
              % (lab, len(g), c.get("fall", 0), c.get("not_fall", 0),
                 len(g) - c.get("fall", 0) - c.get("not_fall", 0)))

    print()
    # 误报率 = 不该报的被判 fall；召回 = 真摔被判 fall
    fp = [r for r in out if r["label"] in
          ("lie_on_furniture", "sit", "bend", "other") and r["verdict"] == "fall"]
    fp_n = len([r for r in out if r["label"] in
                ("lie_on_furniture", "sit", "bend", "other") and r["verdict"] != "error"])
    tp = [r for r in out if r["label"] == "real_fall" and r["verdict"] == "fall"]
    tp_n = len([r for r in out if r["label"] == "real_fall" and r["verdict"] != "error"])

    if fp_n:
        print("  非跌倒被判 fall（误报）: %d/%d = %.1f%%"
              % (len(fp), fp_n, 100.0 * len(fp) / fp_n))
        for r in fp:
            print("     ev%-5d %-16s conf=%.2f  %s"
                  % (r["id"], r["label"], float(r["conf"] or 0), (r["reason"] or "")[:24]))
    if tp_n:
        print("  真摔被判 fall（召回）  : %d/%d = %.1f%%"
              % (len(tp), tp_n, 100.0 * len(tp) / tp_n))
        for r in out:
            if r["label"] == "real_fall" and r["verdict"] != "fall":
                print("     漏 ev%-5d → %s %.2f visible=%s  %s"
                      % (r["id"], r["verdict"], float(r["conf"] or 0),
                         r["visible"], (r["reason"] or "")[:22]))

    # 关键交叉：visible=partial 时判 not_fall 的（会被双证据闸挡掉，不会真降级）
    risky = [r for r in out if r["verdict"] == "not_fall"
             and str(r["visible"]) != "full"]
    if risky:
        print()
        print("  visible≠full 却判 not_fall 的 %d 条（双证据闸会挡住，不进生产）:" % len(risky))
        for r in risky[:6]:
            print("     ev%-5d %-16s visible=%-7s conf=%.2f"
                  % (r["id"], r["label"], r["visible"], float(r["conf"] or 0)))

    if a.csv:
        p = Path(a.csv)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["label", "id", "verdict", "conf", "visible", "reason"])
            w.writeheader()
            for r in out:
                w.writerow(r)
        print("\n  逐条结果已写 %s" % p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
