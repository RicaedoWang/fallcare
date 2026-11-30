#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
risk_smoke.py —— T-802（分级规则表）+ T-805（防误报三层）验收

每条断言都对着真实数据库跑，不 mock 定级逻辑；唯一被关掉的是 LLM 复核
（cfg.api_key="" ），因为验收要的是"规则能不能定级"，不是"模型准不准"。

    python tools/risk_smoke.py
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from server import agent, config, db  # noqa: E402

RESULTS = []


def check(name: str, ok: bool, detail: str = ""):
    RESULTS.append((name, ok, detail))
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", name,
                           ("  — " + detail) if detail else ""), flush=True)


_SEQ = [1000]


def make_event(conn, sid, *, type_="fall", stage="confirmed", score=0.9,
               track=None, with_thumb=False, ev_extra=None):
    tr = track if track is not None else int(time.time() * 1000) % 90000
    _SEQ[0] += 1
    evt = {
        "seq": _SEQ[0],
        "dev": "SMOKE", "ts": db.now_ms(), "type": type_, "stage": stage,
        "score": score,
        "ev": dict({"p_fall": score, "trunk_deg": 62.0 if type_ == "fall" else 8.0,
                    "head_below_hip": 1 if type_ == "fall" else 0, "frames": 15},
                   **(ev_extra or {})),
        "bbox": [80, 60, 160, 200], "track": tr,
    }
    ok, eid = db.insert_event(conn, sid, evt, source="test")
    assert ok, "事件插入失败"
    if with_thumb:
        name = "%d_%d.jpg" % (sid, evt["seq"])
        src = ROOT / "data" / "_smoke" / "fall_320x240.jpg"
        if src.exists():
            (CFG.thumbs_dir / name).write_bytes(src.read_bytes())
            db.attach_thumb(conn, eid, name, src.stat().st_size)
    return eid


def alert_row(conn, aid):
    r = conn.execute("SELECT * FROM alerts WHERE id=?", (aid,)).fetchone()
    return dict(r) if r else None


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="fc_risk_"))
    global CFG
    CFG = config.load()
    CFG.data_dir = tmp
    CFG.logs_dir = tmp / "logs"
    CFG.ensure_dirs()
    CFG.api_key = ""              # 关掉视觉复核，只验规则
    CFG.dispatch_enabled = False  # 投递另有 dispatch_smoke.py 专测
    # 规则表要能被找到：临时目录里放一份
    shutil.copy(ROOT / "data" / "risk_rules.json", tmp / "risk_rules.json")

    conn = db.open_db(CFG.db_path)
    sid = db.start_session(conn, "SMOKE", 115200, "test")

    # ---------------- A. 高置信度确认跌倒 -> L2，且能倒查规则 ----------------
    print("\n[A] 确认跌倒 0.96 → L2，且告警带上 rule_id", flush=True)
    e1 = make_event(conn, sid, type_="fall", stage="confirmed", score=0.96, track=901)
    r1 = agent.triage_event(conn, CFG, e1, use_llm=False, persist=True)
    check("级别 = L2", r1.get("level") == 2, "level=%s" % r1.get("level"))
    check("规则 = R-FALL-HIGH", r1.get("rule_id") == "R-FALL-HIGH", str(r1.get("rule_id")))
    a1 = alert_row(conn, r1.get("alert_id"))
    check("alert.rule_id 已入库", bool(a1 and a1.get("rule_id") == "R-FALL-HIGH"),
          "db rule_id=%s" % (a1 or {}).get("rule_id"))
    check("rule_why 有理由", bool(a1 and a1.get("rule_why")),
          str((a1 or {}).get("rule_why"))[:40])

    # ---------------- B. presence 高分不是危险 ----------------
    print("\n[B] presence 0.95 → L0，不产生告警", flush=True)
    e2 = make_event(conn, sid, type_="presence", stage="", score=0.95, track=902)
    r2 = agent.triage_event(conn, CFG, e2, use_llm=False, persist=True)
    check("级别 = L0", r2.get("level") == 0, "level=%s" % r2.get("level"))
    check("规则 = R-PRESENCE", r2.get("rule_id") == "R-PRESENCE", str(r2.get("rule_id")))
    check("没有 alert_id", not r2.get("alert_id"), "alert_id=%s" % r2.get("alert_id"))

    # ---------------- C. 中等置信度 -> L1，且标记 needs_review ----------------
    print("\n[C] 确认跌倒 0.72 → L1，规则标了 needs_review", flush=True)
    e3 = make_event(conn, sid, type_="fall", stage="confirmed", score=0.72, track=903)
    r3 = agent.triage_event(conn, CFG, e3, use_llm=False, persist=True)
    check("级别 = L1", r3.get("level") == 1, "level=%s" % r3.get("level"))
    check("规则 = R-FALL-MID", r3.get("rule_id") == "R-FALL-MID", str(r3.get("rule_id")))
    check("needs_review = True", r3.get("needs_review") is True, str(r3.get("needs_review")))
    a3 = alert_row(conn, r3.get("alert_id"))
    check("alert 也带 rule_id", bool(a3 and a3.get("rule_id")),
          "rule_id=%s" % (a3 or {}).get("rule_id"))

    # ---------------- D. 误报隔离 ----------------
    print("\n[D] 标误报后，同轨道 10 分钟内不再推同级告警", flush=True)
    e4 = make_event(conn, sid, type_="fall", stage="suspected", score=0.62, track=904)
    r4 = agent.triage_event(conn, CFG, e4, use_llm=False, persist=True)
    aid4 = r4.get("alert_id")
    check("首次 L1 正常建告警", bool(aid4), "alert_id=%s" % aid4)
    n = db.mark_false_alarm(conn, aid4, "家属点了误报")
    check("mark_false_alarm 生效", n == 1, "rowcount=%s" % n)
    e5 = make_event(conn, sid, type_="fall", stage="suspected", score=0.61, track=904)
    r5 = agent.triage_event(conn, CFG, e5, use_llm=False, persist=True)
    check("同轨道第二次被抑制", r5.get("suppressed") == "false_alarm",
          "suppressed=%s" % r5.get("suppressed"))
    check("被抑制时不新建告警", not r5.get("alert_id"), "alert_id=%s" % r5.get("alert_id"))
    # 豁免：高置信度确认跌倒照发
    e6 = make_event(conn, sid, type_="fall", stage="confirmed", score=0.96, track=904)
    r6 = agent.triage_event(conn, CFG, e6, use_llm=False, persist=True)
    check("高置信度跌倒不吃误报隔离（照发）", bool(r6.get("alert_id")),
          "alert_id=%s" % r6.get("alert_id"))

    # ---------------- E. 静默时段：L1 只入库不推送 ----------------
    print("\n[E] 静默时段 L1 → 入库但 channel 标 quiet、不投递", flush=True)
    (tmp / "profile.json").write_text(json.dumps(
        {"name": "测试住户", "age": 78, "alone": True,
         "quiet_hours": ["00:00", "23:59"]}, ensure_ascii=False), encoding="utf-8")
    e7 = make_event(conn, sid, type_="fall", stage="suspected", score=0.58, track=905)
    r7 = agent.triage_event(conn, CFG, e7, use_llm=False, persist=True)
    a7 = alert_row(conn, r7.get("alert_id"))
    check("静默期 L1 仍入库", bool(a7), "alert_id=%s" % r7.get("alert_id"))
    check("channel 标了 quiet", bool(a7 and "quiet" in str(a7.get("channel"))),
          "channel=%s" % (a7 or {}).get("channel"))
    check("quiet_deferred 标记存在", r7.get("quiet_deferred") is True,
          str(r7.get("quiet_deferred")))
    # L2 不受静默限制
    e8 = make_event(conn, sid, type_="fall", stage="confirmed", score=0.97, track=906)
    r8 = agent.triage_event(conn, CFG, e8, use_llm=False, persist=True)
    a8 = alert_row(conn, r8.get("alert_id"))
    check("静默期 L2 照发", bool(a8) and "sms" in str(a8.get("channel")),
          "channel=%s" % (a8 or {}).get("channel"))
    (tmp / "profile.json").unlink()

    # ---------------- F. 同类合并仍生效（别把老能力改坏） ----------------
    print("\n[F] 同轨道两条 L1 → 合并成一条", flush=True)
    e9 = make_event(conn, sid, type_="fall", stage="suspected", score=0.55, track=907)
    r9 = agent.triage_event(conn, CFG, e9, use_llm=False, persist=True)
    e10 = make_event(conn, sid, type_="fall", stage="suspected", score=0.56, track=907)
    r10 = agent.triage_event(conn, CFG, e10, use_llm=False, persist=True)
    check("第二条被合并", r10.get("merged_into") == r9.get("alert_id"),
          "merged_into=%s vs first=%s" % (r10.get("merged_into"), r9.get("alert_id")))
    cnt = conn.execute(
        "SELECT COUNT(*) FROM alerts WHERE event_id IN (?,?)", (e9, e10)).fetchone()[0]
    check("库里只有 1 条告警", cnt == 1, "count=%d" % cnt)

    # ---------------- G. 独居高龄升级（用档案，不编数据） ----------------
    print("\n[G] 独居 78 岁 + 确认跌倒 0.66 → 升到 L2（R-FALL-ALONE-ELDER）", flush=True)
    (tmp / "profile.json").write_text(json.dumps(
        {"name": "测试住户", "age": 78, "alone": True}, ensure_ascii=False), encoding="utf-8")
    e11 = make_event(conn, sid, type_="fall", stage="confirmed", score=0.66, track=908)
    r11 = agent.triage_event(conn, CFG, e11, use_llm=False, persist=True)
    check("级别 = L2", r11.get("level") == 2, "level=%s" % r11.get("level"))
    check("规则 = R-FALL-ALONE-ELDER", r11.get("rule_id") == "R-FALL-ALONE-ELDER",
          str(r11.get("rule_id")))

    # ---------------- H. 终态保护（BUG-015：误报被异步投递覆盖） ----------------
    print("\n[H] 误报标记不被投递线程覆盖，且不再升级", flush=True)
    e12 = make_event(conn, sid, type_="fall", stage="suspected", score=0.57, track=909)
    r12 = agent.triage_event(conn, CFG, e12, use_llm=False, persist=True)
    aid12 = r12.get("alert_id")
    did = db.add_delivery(conn, alert_id=aid12, tier="livein", channel="console",
                          target="local", payload="测试", status="queued",
                          deadline_at=db.now_ms() + 1000)
    db.mark_false_alarm(conn, aid12, "误报")
    # 模拟"投递线程 6 秒后才回过神来"
    db.mark_delivery(conn, did, "sent", sent_at=db.now_ms())
    st = conn.execute("SELECT status FROM deliveries WHERE id=?", (did,)).fetchone()["status"]
    check("投递线程不能把 false_alarm 改回 sent", st == "false_alarm", "status=%s" % st)
    conn.execute("UPDATE deliveries SET deadline_at=? WHERE id=?", (db.now_ms() - 1000, did))
    conn.commit()
    od = [dict(x) for x in db.overdue_deliveries(conn)]
    check("误报告警不进升级队列", all(x["alert_id"] != aid12 for x in od),
          "overdue=%d 条" % len(od))

    # ---------------- 汇总 ----------------
    ok = sum(1 for _, o, _ in RESULTS if o)
    total = len(RESULTS)
    print("\n%s  %d/%d 通过" % ("=" * 46, ok, total))
    for name, o, d in RESULTS:
        if not o:
            print("  未通过：%s  %s" % (name, d))
    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if ok == total else 1


CFG = None

if __name__ == "__main__":
    raise SystemExit(main())
