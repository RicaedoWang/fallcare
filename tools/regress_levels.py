#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""regress_levels.py —— 定级回归：对指定条件的事件重跑 triage_event（不落库）。

为什么要有它：改 prompt、改工具签名、改规则表都可能悄悄改变级别。
没有逐条对比，就只能靠"看起来没问题"验收 —— 那不是验收，是许愿。

用法：
    # 改动前，存一份基线
    python -u tools/regress_levels.py --where "type='fall' AND stage='confirmed'" \
        --out data/base_before.csv
    # 改动后，对比
    python -u tools/regress_levels.py --where "type='fall' AND stage='confirmed'" \
        --out data/base_after.csv --compare data/base_before.csv

注意：默认 use_llm=False，只跑规则档（不花钱、不调大模型、不写 verdicts）。
加 --llm 才走完整 Agent 路径，那时候 _auto_review 可能往 verdicts 落记录，
alerts 仍不会写（persist=False）。
"""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server import agent, config, db          # noqa: E402

FIELDS = ["event_id", "level", "rule_level", "rule_id",
          "mode", "ok", "error"]


def run(where: str, out: Path, limit: int, use_llm: bool) -> list:
    cfg = config.load()
    cfg.ensure_dirs()
    conn = db.open_db(cfg.db_path)
    try:
        rs = conn.execute(
            "SELECT id FROM events WHERE %s ORDER BY id LIMIT %d" % (where, limit)
        ).fetchall()
        print("匹配事件 %d 条（where: %s）" % (len(rs), where), flush=True)
        rows = []
        for i, r in enumerate(rs, 1):
            eid = int(r["id"])
            try:
                res = agent.triage_event(conn, cfg, eid, use_llm=use_llm, persist=False)
                rows.append({
                    "event_id": eid,
                    "level": res.get("level"),
                    "rule_level": res.get("rule_level"),
                    "rule_id": res.get("rule_id"),
                    "mode": res.get("mode"),
                    "ok": res.get("ok"),
                    "error": (res.get("error") or "")[:80],
                })
            except Exception as e:
                rows.append({"event_id": eid, "level": "", "rule_level": "",
                             "rule_id": "", "mode": "exception", "ok": False,
                             "error": "%s: %s" % (type(e).__name__, str(e)[:60])})
            if i % 20 == 0:
                print("  ... %d/%d" % (i, len(rs)), flush=True)
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(rows)
        print("已写入 %s（%d 条）" % (out, len(rows)), flush=True)
        return rows
    finally:
        conn.close()


def compare(before: Path, after: Path) -> int:
    def load(p):
        with p.open(encoding="utf-8") as f:
            return {int(r["event_id"]): r for r in csv.DictReader(f)}

    a, b = load(before), load(after)
    common = sorted(set(a) & set(b))
    diff_level = [k for k in common if str(a[k]["level"]) != str(b[k]["level"])]
    diff_rule = [k for k in common if str(a[k]["rule_id"]) != str(b[k]["rule_id"])]
    print("\n=== 对比 %s vs %s ===" % (before.name, after.name))
    print("  基线事件          : %d" % len(a))
    print("  本次事件          : %d" % len(b))
    print("  共同事件          : %d" % len(common))
    print("  level 变化        : %d" % len(diff_level))
    print("  rule_id 变化      : %d" % len(diff_rule))
    for k in diff_level[:20]:
        print("    ev%-6s L%s(%s) -> L%s(%s)"
              % (k, a[k]["level"], a[k]["rule_id"], b[k]["level"], b[k]["rule_id"]))
    if not diff_level and not diff_rule and len(a) == len(b):
        print("  逐条一致，PASS")
        return 0
    print("  存在差异，FAIL")
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="定级回归（不落库）")
    ap.add_argument("--where", required=True, help="SQL WHERE 片段")
    ap.add_argument("--out", required=True)
    ap.add_argument("--limit", type=int, default=300)
    ap.add_argument("--llm", action="store_true",
                    help="走完整 Agent 路径（慢、花钱）；默认只跑规则档")
    ap.add_argument("--compare", default=None, help="与基线 CSV 对比")
    a = ap.parse_args()
    rows = run(a.where, Path(a.out), a.limit, a.llm)
    if not rows:
        print("没有匹配的事件")
        return 1
    if a.compare:
        return compare(Path(a.compare), Path(a.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
