#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dispatch_smoke.py —— T-803 / T-804 验收脚本

验三条，每条都必须有可观察的证据，不许"跑完没报错就算过"：

  A. 注入一条 score=0.96 的 confirmed 跌倒 → deliveries 出现 status=sent
  B. 掐掉 ack → 到期后自动升级到下一层级，deliveries 多一行
  C. webhook 地址是坏的 → status=failed 且 error 有原因，alerts 照样落库

用法
----
    python tools/webhook_sink.py --port 8899        # 另一个窗口先起收信器
    python tools/dispatch_smoke.py
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from server import agent, config, db, dispatch  # noqa: E402

RESULTS = []


def check(name: str, ok: bool, detail: str = ""):
    detail = "" if detail is None else str(detail)
    RESULTS.append((name, ok, detail))
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", name, ("  — " + detail) if detail else ""),
          flush=True)


def make_event(conn, sid, *, score=0.96, stage="confirmed", track=1, typ="fall"):
    evt = {
        "seq": 1, "dev": "smoke", "ts": db.now_ms(), "type": typ, "stage": stage,
        "score": score, "track": track, "thumb": 0,
        "ev": {"p_fall": score, "trunk_deg": 71.4, "leg_ext": 0.12, "frames": 18},
    }
    ok, eid = db.insert_event(conn, sid, evt, thumb_path=None, source="test")
    return eid


def wait_deliveries(conn, alert_id, want_status=None, timeout=8.0):
    # want_status 允许传元组：微信这类通道成功记 submitted（网关受理无回执），
    # 不再记 sent，写死单值会让本脚本误判"没发出去"（BUG-064）。
    want = (want_status,) if isinstance(want_status, str) else want_status
    t_end = time.time() + timeout
    while time.time() < t_end:
        rows = db.deliveries_for_alert(conn, alert_id)
        if rows and (want is None or any(r["status"] in want for r in rows)):
            return [dict(r) for r in rows]
        time.sleep(0.2)
    return [dict(r) for r in db.deliveries_for_alert(conn, alert_id)]


def main():
    cfg = config.load()
    cfg.ensure_dirs()
    cfg.dispatch_enabled = True
    conn = db.open_db(cfg.db_path)

    n_pb = dispatch.ensure_playbooks(conn, cfg)
    print("装载预案 %d 条 → %s" % (n_pb, cfg.db_path), flush=True)
    print("webhook 覆盖 = %r" % (cfg.webhook_url or "(未设置，用 contacts.json 里的地址)"),
          flush=True)

    # ---------------- A. 真实投递 ----------------
    print("\n[A] 高置信度确认跌倒 → 是否真的发出去了", flush=True)
    sid = db.start_session(conn, "SMOKE-A", 115200, "test")
    # 用一个没被用过的 track：merge_window 是 300 s，同一 track 会被合并成一条，
    # 那样这条验收就变成了"验证去重"，不是"验证投递"。
    eid = make_event(conn, sid, track=900 + int(time.time()) % 90)
    r = agent.triage_event(conn, cfg, eid, use_llm=False, persist=True)
    print("    triage: level=%s mode=%s alert=%s" % (r.get("level"), r.get("mode"),
                                                     r.get("alert_id")), flush=True)
    check("定级为 L2", r.get("level") == 2, "level=%s" % r.get("level"))
    aid = r.get("alert_id")
    check("告警已落库", bool(aid), "alert_id=%s" % aid)

    rows = wait_deliveries(conn, aid, ("sent", "submitted")) if aid else []
    sent = [x for x in rows if x["status"] in ("sent", "submitted")]
    check("出现 status=sent 的投递", bool(sent),
          "%d 条，通道=%s" % (len(sent), [x["channel"] for x in sent]))
    if sent:
        check("sent_at 有值", sent[0]["sent_at"] is not None)
        body = (sent[0]["payload"] or "")
        print("    ---- 实际发出的正文 ----", flush=True)
        for line in body.splitlines():
            print("    " + line, flush=True)
        for kw in ("确认跌倒", "置信度", "建议"):
            check("正文含「%s」" % kw, kw in body)
    print("    DB 记录：", flush=True)
    for x in rows:
        print("      #%s tier=%s ch=%s status=%s err=%s" % (
            x["id"], x["tier"], x["channel"], x["status"], x["error"]), flush=True)

    # ack 能停掉升级计时
    if aid:
        db.ack_alert(conn, aid)
        after = db.deliveries_for_alert(conn, aid)
        check("ack 后投递转为 acked",
              all(x["status"] == "acked" for x in after),
              [x["status"] for x in after])

    # ---------------- B. 超时升级 ----------------
    print("\n[B] 掐掉 ack → 是否自动升级到下一层", flush=True)
    sid2 = db.start_session(conn, "SMOKE-B", 115200, "test")
    eid2 = make_event(conn, sid2, track=700 + int(time.time()) % 90)
    r2 = agent.triage_event(conn, cfg, eid2, use_llm=False, persist=True)
    aid2 = r2.get("alert_id")
    rows2 = wait_deliveries(conn, aid2, ("sent", "submitted")) if aid2 else []
    first = [x for x in rows2 if x["status"] in ("sent", "submitted")]
    check("第一层已投递", bool(first), "%s" % ([x["tier"] for x in first]))

    if aid2 and first:
        # 把 deadline 拨到过期，模拟"90 秒没人理"
        conn.execute("UPDATE deliveries SET deadline_at=? WHERE alert_id=?",
                     (db.now_ms() - 1000, aid2))
        conn.commit()
        acts = dispatch.sweep(conn, cfg)
        time.sleep(1.0)
        rows3 = db.deliveries_for_alert(conn, aid2)
        escalated = [dict(x) for x in rows3 if x["escalated_from"]]
        check("产生升级投递", bool(escalated),
              "→ %s" % ([x["tier"] for x in escalated]))
        if escalated:
            check("升级后仍是已发出态", any(x["status"] in ("sent", "submitted") for x in escalated),
                  [x["status"] for x in escalated])
            check("升级层级更高", escalated[0]["tier"] != first[0]["tier"],
                  "%s -> %s" % (first[0]["tier"], escalated[0]["tier"]))
        for a in acts:
            print("      sweep: %s" % json.dumps(a, ensure_ascii=False)[:160], flush=True)

    # ---------------- C. 坏通道不炸 ----------------
    print("\n[C] webhook 换成坏地址 → 必须 failed 且入库不受影响", flush=True)
    bad_dir = cfg.data_dir / "_smoke_bad"
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "contacts.json").write_text(json.dumps({
        "members": [{
            "id": "m_bad", "name": "坏通道测试员", "relation": "子女", "tier": "child",
            "channels": [{"type": "webhook", "target": "http://127.0.0.1:9/nope"}],
        }]
    }, ensure_ascii=False), encoding="utf-8")

    cfg_c = config.load()
    cfg_c.dispatch_enabled = False        # 这一条先只落库，投递由下面手工触发
    sid3 = db.start_session(conn, "SMOKE-C", 115200, "test")
    eid3 = make_event(conn, sid3, track=800 + int(time.time()) % 90)
    r3 = agent.triage_event(conn, cfg_c, eid3, use_llm=False, persist=True)

    cfg_bad = config.load()
    cfg_bad.data_dir = bad_dir            # 只让联系人走坏地址，库还是同一个
    cfg_bad.webhook_url = ""
    cfg_bad.notify_timeout_s = 1.5
    aid3 = r3.get("alert_id")
    check("告警仍照常落库", bool(aid3), "alert_id=%s" % aid3)

    try:
        out = dispatch.dispatch(conn, cfg_bad, aid3, force=True)
        failed = [d for d in out.get("deliveries", []) if not d["ok"]]
        check("坏地址返回 failed", bool(failed), "%s" % ([d["error"] for d in failed][:1]))
        if failed:
            check("error 有原因", bool(failed[0].get("error")),
                  str(failed[0]["error"])[:80])
        persisted = [dict(x) for x in db.deliveries_for_alert(conn, aid3)
                     if x["status"] == "failed"]
        check("失败也写进 deliveries 表", bool(persisted),
              "%d 行 status=failed" % len(persisted))
    except Exception as e:
        check("坏通道抛异常（不该发生）", False, "%s: %s" % (type(e).__name__, e))

    # 结论
    ok = sum(1 for _, o, _ in RESULTS if o)
    bad = [n for n, o, _ in RESULTS if not o]
    print("\n" + "=" * 62, flush=True)
    print("结果：%d/%d 通过" % (ok, len(RESULTS)), flush=True)
    if bad:
        print("未通过：%s" % "、".join(bad), flush=True)
    print("=" * 62, flush=True)
    conn.close()
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
