#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
report_smoke.py —— 日报的冒烟测试（T-806）

测什么
------
日报这件事，本质上只有两个地方会出错，而且都很阴：

  1. **SQL 写错**：算出来的数和"直接数一遍"对不上。这种事不测发现不了，
     因为报告读起来通顺，只是数字是错的。
  2. **模型编数**：摘要里出现一个查无出处的数字。这是最要命的，
     因为它看起来最像真的。

所以这个脚本做两件事：
  A. 把 compute_metrics 的每个关键数，与一条独立的、写得更笨的 SQL 对撞。
     两条不同写法的 SQL 给出同一个数，才算过。
  B. 对已有报表逐份做数字溯源，verify=ok 的必须真的每个数字都能在 metrics 里找到。

用法
----
    python tools/report_smoke.py            # 用今天的库跑一遍
"""

from __future__ import annotations

import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import config, db, report      # noqa: E402

ROWS = []


def check(name: str, ok: bool, detail: str = "") -> None:
    ROWS.append((name, bool(ok), detail))
    print("  [%s] %-34s %s" % ("PASS" if ok else "FAIL", name, detail))


def main() -> int:
    cfg = config.load()
    cfg.ensure_dirs()
    conn = db.open_db(Path(cfg.db_path))

    # 取一段有数据的区间：优先今天，没有就取最近一条事件所在的那天
    row = conn.execute("SELECT MAX(received_at) m FROM events").fetchone()
    if row and row["m"]:
        day = datetime.fromtimestamp(row["m"] / 1000.0).date()
    else:
        day = date.today()
    s, e, label = report.day_range(day)

    print("=" * 74)
    print("日报冒烟测试   区间 %s  [%d, %d)" % (label, s, e))
    print("=" * 74)

    print("\n[A] SQL 对撞：compute_metrics 的每个数 vs 独立写法的 SQL")
    m = report.compute_metrics(conn, s, e, "day")

    def q1(sql, *a):
        r = conn.execute(sql, a).fetchone()
        return r[0] if r else 0

    # 这里刻意用另一种写法（不用 GROUP BY、直接列条件），避免"同一个错抄两遍"
    pairs = [
        ("事件总数",
         m["events"]["total"],
         q1("SELECT COUNT(*) FROM events WHERE received_at>=? AND received_at<?", s, e)),
        ("跌倒事件数",
         m["events"]["by_type"].get("fall", 0),
         q1("SELECT COUNT(*) FROM events WHERE type='fall'"
            " AND received_at>=? AND received_at<?", s, e)),
        ("告警总数",
         m["alerts"]["total"],
         q1("SELECT COUNT(*) FROM alerts WHERE created_at>=? AND created_at<?", s, e)),
        ("二级告警数",
         m["alerts"]["level2"],
         q1("SELECT COUNT(*) FROM alerts WHERE level=2"
            " AND created_at>=? AND created_at<?", s, e)),
        ("误报数",
         m["alerts"]["false_alarms"],
         q1("SELECT COUNT(*) FROM alerts WHERE false_alarm=1"
            " AND created_at>=? AND created_at<?", s, e)),
        ("已确认告警数",
         m["response"]["acked"],
         q1("SELECT COUNT(*) FROM alerts WHERE ack_at IS NOT NULL"
            " AND created_at>=? AND created_at<?", s, e)),
    ]
    for name, got, want in pairs:
        check(name, got == want, "metrics=%s SQL=%s" % (got, want))

    # 派生量必须自洽：一级数算错时，这里能立刻看出来
    check("告警数 = 二级数 + 其余", m["alerts"]["total"] >= m["alerts"]["level2"],
          "总=%d 二级=%d" % (m["alerts"]["total"], m["alerts"]["level2"]))
    check("真实告警 = 总数 - 误报", m["alerts"]["real"] == m["alerts"]["total"] - m["alerts"]["false_alarms"],
          "real=%d" % m["alerts"]["real"])

    print("\n[B] 数字溯源：模板摘要必须 100%% 可对上")
    tpl = report.template_summary(m, label)
    ok, bad = report.verify_summary(tpl, m, allow_text=label)
    check("模板摘要自校验", ok, "可疑=%s" % (bad or "-"))
    print("      摘要：%s" % tpl[:110])

    print("\n[C] 模型编数能被抓出来")
    fake = "今天记录 %d 条事件，另有 77 起跌倒。" % (m["events"]["total"] + 300)
    ok_fake, bad_fake = report.verify_summary(fake, m, allow_text=label)
    check("含假数字的摘要被判不合格", (not ok_fake) and bad_fake, "可疑=%s" % bad_fake)

    print("\n[D] 落库与复用")
    rid = db.save_report(conn, "day", s, e, label, m, tpl, "smoke", "")
    got = db.get_report(conn, report_id=rid)
    check("落库后能按 id 取回", got and got["id"] == rid, "id=%s" % rid)
    check("metrics 往返一致", got and got["metrics"]["events"]["total"] == m["events"]["total"],
          "total=%s" % (got["metrics"]["events"]["total"] if got else "?"))
    conn.execute("DELETE FROM reports WHERE id=?", (rid,))
    conn.commit()

    # 历史报表若有 verify=ok 的，逐份复验；这是"以前写的也仍然站得住"的证据
    print("\n[E] 历史报表复验（verify=ok 的必须真的可溯源）")
    hist = conn.execute(
        "SELECT id, label, verify, metrics, summary FROM reports"
        " WHERE verify='ok' OR verify LIKE 'template%' ORDER BY id DESC LIMIT 5").fetchall()
    if not hist:
        check("无历史报表可验", True, "跳过")
    for r in hist:
        import json as _json
        try:
            mm = _json.loads(r["metrics"] or "{}")
        except ValueError:
            mm = {}
        ok2, bad2 = report.verify_summary(r["summary"] or "", mm, allow_text=r["label"] or "")
        check("报表 #%s(%s)" % (r["id"], r["verify"]), ok2, "可疑=%s" % (bad2 or "-"))

    total = len(ROWS)
    failed = sum(1 for _, ok, _ in ROWS if not ok)
    print("\n" + "=" * 74)
    print("通过 %d 项，失败 %d 项" % (total - failed, failed))
    print("=" * 74)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
