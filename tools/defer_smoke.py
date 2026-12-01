#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""defer_smoke.py —— B 方案（躺家具 L1 延迟投递）的验收脚本

要证明的不是"代码没报错"，而是下面五条，每条都要有可观察证据：

  A. L1 + scene_lie_on_furniture  → 设了 deferred_until，dispatch 拒发
  B. 到期之后                     → sweep 补发，deliveries 出现 sent
  C. L2 + scene_lie_on_furniture  → **不延迟**，立即发（真摔不能等）
  D. L1 但无该信号                → **不延迟**，立即发（没有证据就不敢拖）
  E. 延迟中同 track 出现 L2        → **提前发**，不能等 30 分钟

只跑副本：数据目录指到 data/_defer，绝不碰真实库。

用法
----
    D:\\anaconda\\envs\\fallcare\\python.exe tools/defer_smoke.py
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from server import agent, config, db, dispatch  # noqa: E402

RESULTS = []


def check(name: str, ok: bool, detail: str = ""):
    detail = "" if detail is None else str(detail)
    RESULTS.append((name, ok, detail))
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", name,
                          ("  — " + detail) if detail else ""), flush=True)


def make_env() -> config.Settings:
    """在 data/_defer 造一个干净环境：库给空壳，配置与联系人抄真的。"""
    dst = ROOT / "data" / "_defer"
    dst.mkdir(parents=True, exist_ok=True)
    for name in ("contacts.json", "playbooks.json", "risk_rules.json", "profile.json"):
        src = ROOT / "data" / name
        if src.exists():
            shutil.copy2(src, dst / name)
    # 空库比 VACUUM 副本更干净：这套验收只关心新建的告警，历史数据全是噪音
    dbp = dst / "fallcare.db"
    if dbp.exists():
        dbp.unlink()
    # 档案里的 quiet_hours（22:30~06:30）会让 L1 在夜间直接不投递——
    # 延迟逻辑就永远测不到（2026-12-01 在 22:32 跑，A~E 全 FAIL 才发现）。
    # 这套验收只测"延迟"这一层，把副本档案的静默时段摘掉；
    # 静默时段本身是另一条产品行为，不该混进这里。
    prof = dst / "profile.json"
    if prof.exists():
        try:
            p = json.loads(prof.read_text(encoding="utf-8"))
            p["quiet_hours"] = []
            prof.write_text(json.dumps(p, ensure_ascii=False, indent=2), encoding="utf-8")
        except (ValueError, OSError):
            pass
    cfg = config.load()
    cfg.data_dir = dst
    cfg.logs_dir = dst / "logs"
    cfg.dispatch_enabled = True
    cfg.defer_furniture_s = 1800
    cfg.ensure_dirs()
    return cfg


_SEQ = [0]


def new_event(conn, sid, ev_id_hint: str, track: int, stage: str, score: float) -> int:
    # seq 必须唯一：insert_event 按 (session_id, seq) 去重，全填 1 的话
    # 第二条开始会拿到前一条的 id，测试看起来"插入了"其实全指向同一行
    _SEQ[0] += 1
    ev = {"type": "fall", "stage": stage, "score": score, "p_fall": score,
          "trunk_deg": -1, "head_below_hip": 0, "leg_ext": 0, "frames": 2,
          "track": track, "seq": _SEQ[0], "dev": "k230d", "ts": 1000,
          "bbox": [10, 10, 200, 150]}
    ok, eid = db.insert_event(conn, sid, ev, source="defer_smoke")
    if not ok:
        raise RuntimeError("插入事件失败：%s" % (eid,))
    return int(eid)


def ctx_lie() -> str:
    return json.dumps({"signals": [{"signal": "scene_lie_on_furniture"}],
                       "dropped": [], "scene": "躺在沙发上"}, ensure_ascii=False)


def deliveries_of(conn, aid):
    return [dict(r) for r in db.deliveries_for_alert(conn, aid)]


def main() -> int:
    cfg = make_env()
    conn = db.open_db(cfg.db_path)
    sid = db.start_session(conn, "DEFER", 921600, "test")
    n_pb = dispatch.ensure_playbooks(conn, cfg)
    print("副本库 %s / 预案 %d 条 / 延迟 %ds\n"
          % (cfg.db_path, n_pb, cfg.defer_furniture_s), flush=True)

    # ---------------- A. L1 + 躺家具信号 → 延迟 ----------------
    print("[A] L1 + 躺家具信号 → 应该延迟，不该发", flush=True)
    e1 = new_event(conn, sid, "A", track=1, stage="confirmed", score=0.40)
    a1 = agent._emit_alert(conn, cfg, {"id": e1, "type": "fall", "stage": "confirmed",
                                       "score": 0.40},
                           1, "建议看一眼画面", "疑似跌倒，建议看一眼画面",
                           info={}, rule={"rule_id": "R-FALL-NOTFALL", "why": "复核 not_fall"},
                           context_signals=ctx_lie(), agent_delta=0)
    row = conn.execute("SELECT * FROM alerts WHERE id=?", (a1,)).fetchone()
    du = row["deferred_until"]
    check("deferred_until 已设置", bool(du) and int(du) > db.now_ms(),
          "约 %d 秒后" % (int((int(du) - db.now_ms()) / 1000) if du else -1))
    check("级别仍是 L1（没被压级）", int(row["level"]) == 1, "level=%s" % row["level"])
    check("落库时没投递", not deliveries_of(conn, a1), "deliveries 为空")
    r = dispatch.dispatch(conn, cfg, a1)
    check("直接调 dispatch 被拒发", bool(r.get("skipped")), r.get("skipped"))
    check("拒发后依然没有投递", not deliveries_of(conn, a1))

    # ---------------- B. 到期 → 补发 ----------------
    print("\n[B] 把时间拨到过期，sweep 应该补发", flush=True)
    conn.execute("UPDATE alerts SET deferred_until=? WHERE id=?", (db.now_ms() - 1000, a1))
    conn.commit()
    due = db.due_deferred_alerts(conn)
    check("due_deferred_alerts 捞到了它", any(int(x["id"]) == a1 for x in due),
          "共 %d 条" % len(due))
    acts = dispatch.sweep(conn, cfg)
    rel = [x for x in acts if x.get("deferred_release") and x.get("alert_id") == a1]
    check("sweep 补发了它", bool(rel), json.dumps(rel[:1], ensure_ascii=False)[:120])
    dv = deliveries_of(conn, a1)
    check("deliveries 出现了已发送记录", bool(dv) and any(
        d["status"] in ("sent", "submitted") for d in dv),
        " / ".join("%s=%s" % (d["tier"], d["status"]) for d in dv))

    # ---------------- C. L2 + 躺家具信号 → 不延迟 ----------------
    print("\n[C] L2 + 躺家具信号 → 必须立即发（真摔不能等）", flush=True)
    e2 = new_event(conn, sid, "C", track=2, stage="confirmed", score=0.92)
    a2 = agent._emit_alert(conn, cfg, {"id": e2, "type": "fall", "stage": "confirmed",
                                       "score": 0.92},
                           2, "立即联系住户", "确认跌倒，置信度 0.92",
                           info={}, rule={"rule_id": "R-FALL-HIGH", "why": "score 0.92"},
                           context_signals=ctx_lie(), agent_delta=0)
    row2 = conn.execute("SELECT * FROM alerts WHERE id=?", (a2,)).fetchone()
    check("L2 的 deferred_until 为空", row2["deferred_until"] is None,
          "deferred_until=%s" % row2["deferred_until"])
    dv2 = []
    for _ in range(25):                       # 投递在线程里，等它落地
        dv2 = deliveries_of(conn, a2)
        if dv2:
            break
        import time as _t
        _t.sleep(0.2)
    check("L2 已实际投出", bool(dv2), " / ".join("%s=%s" % (d["tier"], d["status"]) for d in dv2))

    # ---------------- D. L1 无信号 → 不延迟 ----------------
    print("\n[D] L1 但无躺家具信号 → 不该延迟", flush=True)
    e3 = new_event(conn, sid, "D", track=3, stage="confirmed", score=0.45)
    a3 = agent._emit_alert(conn, cfg, {"id": e3, "type": "fall", "stage": "confirmed",
                                       "score": 0.45},
                           1, "建议看一眼画面", "疑似跌倒，建议看一眼画面",
                           info={}, rule={"rule_id": "R-FALL-MID", "why": "score 0.45"},
                           context_signals=None, agent_delta=0)
    row3 = conn.execute("SELECT * FROM alerts WHERE id=?", (a3,)).fetchone()
    check("无信号时不延迟", row3["deferred_until"] is None,
          "deferred_until=%s" % row3["deferred_until"])
    dv3 = []
    for _ in range(25):
        dv3 = deliveries_of(conn, a3)
        if dv3:
            break
        import time as _t
        _t.sleep(0.2)
    check("无信号时立即投出", bool(dv3), "%d 条" % len(dv3))

    # ---------------- E. 延迟中同 track 出 L2 → 提前发 ----------------
    print("\n[E] 延迟期间同 track 出现 L2 → 必须提前发", flush=True)
    e4 = new_event(conn, sid, "E", track=9, stage="confirmed", score=0.38)
    a4 = agent._emit_alert(conn, cfg, {"id": e4, "type": "fall", "stage": "confirmed",
                                       "score": 0.38},
                           1, "建议看一眼画面", "疑似跌倒，建议看一眼画面",
                           info={}, rule={"rule_id": "R-FALL-NOTFALL", "why": "复核 not_fall"},
                           context_signals=ctx_lie(), agent_delta=0)
    check("E 的告警处于延迟中", not deliveries_of(conn, a4))
    e5 = new_event(conn, sid, "E2", track=9, stage="confirmed", score=0.95)
    a5 = agent._emit_alert(conn, cfg, {"id": e5, "type": "fall", "stage": "confirmed",
                                       "score": 0.95},
                           2, "立即联系住户", "确认跌倒，置信度 0.95",
                           info={}, rule={"rule_id": "R-FALL-HIGH", "why": "score 0.95"},
                           context_signals=None, agent_delta=0)
    due2 = db.due_deferred_alerts(conn)
    check("同 track 出 L2 后，未到期的也进补发队列",
          any(int(x["id"]) == a4 for x in due2), "共 %d 条" % len(due2))
    dispatch.sweep(conn, cfg)
    dv4 = deliveries_of(conn, a4)
    check("E 的 L1 提前投出", bool(dv4),
          " / ".join("%s=%s" % (d["tier"], d["status"]) for d in dv4))
    check("E2 的 L2 也投出", bool(deliveries_of(conn, a5)))

    # ---------------- 汇总 ----------------
    print("\n" + "=" * 62)
    ok = sum(1 for _, k, _ in RESULTS if k)
    print("结果：%d/%d 通过" % (ok, len(RESULTS)))
    print("=" * 62)
    for name, k, detail in RESULTS:
        if not k:
            print("  FAIL: %s  %s" % (name, detail))
    conn.close()
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
