#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""过渡态验收：端侧只给 suspected、但实测横躺且刚直立过的事件，云端能不能救回来。

背景（2026-12-01 夜 A 测试）：
    用户真躺到地板上，端侧给的是 suspected ——
        stage=suspected  score=0.340  trunk=90.0  upright_ago=923ms
    score 差 0.01 到 FALL_SCORE=0.35，端侧不肯 confirmed。
    主机侧「suspected 封顶 L1」是老产品约束，于是真摔只发 L1、连云端都没送。

本工具验的是新加的 R-FALL-TRANSITION：
    suspected + trunk≥45 + 2 秒内直立过  →  送云端复核
    复核 fall ≥0.75                      →  L2（才允许破例）
    其余一切情况                          →  维持 L1

**这个工具的立场是「先证明它不会炸误报」，不是「证明它能救真摔」。**
全库只有 3 条符合形态，其中 ev912 是弯腰、ev2160 是真躺地 —— 天然的一假一真对照组。
两条都判对，规则才敢上生产。

用法：
    python -u tools/transition_smoke.py                  # 三条真实样本，真调云端
    python -u tools/transition_smoke.py --stub 0.90      # 桩化复核=fall，验规则边界
    python -u tools/transition_smoke.py --stub 0.90 --verdict not_fall
    python -u tools/transition_smoke.py --ids 2160,912

安全：自动在 data/_transition/ 下建库副本，真实库一条不写。
      （cfg.db_path 也指向副本，防止 _dispatch_async 之类的旁路写回真实库）
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server import agent as agent_mod          # noqa: E402
from server import config, db, risk            # noqa: E402

# 全库符合「suspected + trunk≥45 + up_ago≤2s」的全部事件（2026-12-01 实测，只有这 3 条）
DEFAULT_IDS = "2160,912,1264"

# 人工看图结论，用来判断云端判得对不对
KNOWN = {
    2160: ("真躺在地面", "A 测试时用户配合躺到地板上；端侧烧 NORMAL?，躯干 90°"),
    912: ("弯腰", "黑色短袖弯腰在柜子前，端侧烧 NORMAL，score=0.000"),
    1264: ("俯身/趴，头出画", "只见躯干和手臂，头在画面外，端侧烧 NORMAL"),
}


def make_copy(src: Path, dst_dir: Path) -> Path:
    dst_dir.mkdir(parents=True, exist_ok=True)
    out = dst_dir / ("transition_%s.db" % time.strftime("%Y%m%d_%H%M%S"))
    s = sqlite3.connect(str(src))
    try:
        s.execute("VACUUM INTO '%s'" % str(out).replace("'", "''"))
    finally:
        s.close()
    return out


def read_event(conn, eid: int) -> dict | None:
    row = conn.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
    return dict(row) if row else None


def prep(conn, cfg, eid: int) -> None:
    """把这条事件在副本里恢复成「从未处置过」的状态。

    必须清掉 verdict 和 alert，否则：
      - box["verdict"] 直接从库里读到历史结论，_auto_review 根本不会重新跑
      - 历史 alert 会让 _emit_alert 走合并分支，测出来的是「合并后的级别」
    这个坑 landing_check 踩过一次（历史 L2 把结论盖掉了）。
    """
    conn.execute("DELETE FROM verdicts WHERE event_id=?", (eid,))
    conn.execute("DELETE FROM alerts WHERE event_id=?", (eid,))
    conn.commit()


def run_one(conn, cfg, eid: int, stub: tuple | None) -> dict:
    ev = read_event(conn, eid)
    if ev is None:
        return {"id": eid, "error": "事件不存在"}

    prep(conn, cfg, eid)
    is_tr = agent_mod.is_cloud_transition(ev)

    # 桩化复核：只替换 _auto_review，规则/闸门/落库全走真实代码
    orig = agent_mod._auto_review
    if stub is not None:
        verdict, conf, visible = stub

        def _fake(conn_, cfg_, ev_, write=True):
            return {"verdict": verdict, "confidence": conf, "visible": visible,
                    "reason": "stub：固定 %s %.2f" % (verdict, conf),
                    "trajectory": "already_down" if verdict == "fall" else "upright",
                    "frames_used": 0, "model": "stub", "latency_ms": 0}

        agent_mod._auto_review = _fake
    try:
        t0 = time.time()
        res = agent_mod.triage_event(conn, cfg, eid, use_llm=True, persist=True)
        ms = (time.time() - t0) * 1000
    finally:
        agent_mod._auto_review = orig

    # verdict 优先取 triage 的返回值（result.update 里有 box["verdict"]）。
    # 桩化路径不会写 verdicts 表，读库读不到，只能从这里拿。
    vinfo = None
    rv = res.get("verdict")
    if rv:
        vinfo = {"verdict": rv.get("verdict"), "conf": rv.get("confidence"),
                 "visible": rv.get("visible"), "reason": (rv.get("reason") or "")[:30]}
    else:
        v = conn.execute(
            "SELECT verdict, confidence, raw FROM verdicts WHERE event_id=? "
            "ORDER BY id DESC LIMIT 1", (eid,)).fetchone()
        if v:
            try:
                raw = json.loads(v["raw"] or "{}")
            except Exception:
                raw = {}
            vinfo = {"verdict": v["verdict"], "conf": v["confidence"],
                     "visible": raw.get("visible"),
                     "reason": (raw.get("reason") or "")[:30]}

    a = conn.execute(
        "SELECT id, level, rule_id, deferred_until, channel FROM alerts "
        "WHERE event_id=? ORDER BY id DESC LIMIT 1", (eid,)).fetchone()
    # 投递层级：不真投，用同一套 pick_playbook 算「会通知到谁」
    tiers = []
    if a:
        ev_row = conn.execute("SELECT stage FROM events WHERE id=?", (eid,)).fetchone()
        pb = db.pick_playbook(conn, "fall", ev_row["stage"] if ev_row else "fall",
                              int(a["level"]))
        if pb is not None:
            try:
                tiers = json.loads(pb["recipients"] or "[]")
            except Exception:
                tiers = []

    return {
        "id": eid, "is_transition": is_tr, "stage": ev.get("stage"),
        "score": ev.get("score"), "trunk": ev.get("trunk_deg"),
        "up_ago": ev.get("upright_ago_ms"),
        "verdict": vinfo,
        "level": None if not a else int(a["level"]),
        "rule_id": None if not a else a["rule_id"],
        "deferred": bool(a and a["deferred_until"]),
        "tiers": tiers,
        "mode": res.get("mode"),
        "latency_ms": round(ms),
        "held": res.get("notfall_held"),
        "error": res.get("error"),
    }


def _counts(p: Path) -> dict:
    c = sqlite3.connect(str(p))
    try:
        return {
            "events": c.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            "alerts": c.execute("SELECT COUNT(*) FROM alerts").fetchone()[0],
            "verdicts": c.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0],
        }
    finally:
        c.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="过渡态（R-FALL-TRANSITION）验收")
    ap.add_argument("--ids", default=DEFAULT_IDS, help="逗号分隔的事件 id")
    ap.add_argument("--stub", type=float, help="桩化复核置信度（配合 --verdict）")
    ap.add_argument("--verdict", default="fall", choices=["fall", "not_fall", "unclear"])
    ap.add_argument("--visible", default="full", choices=["full", "partial", "none"])
    a = ap.parse_args()

    cfg = config.load()
    cfg.ensure_dirs()
    cfg.dispatch_enabled = False        # 不真投；层级用 pick_playbook 算
    cfg.merge_window_s = 0              # 不和历史合并，测这条事件自己的行为
    cfg.false_alarm_suppress_s = 0
    # 静默时段会让 L1 直接入 dashboard(quiet)，看不出延迟行为
    _orig_profile = agent_mod.load_profile
    agent_mod.load_profile = lambda c: dict(_orig_profile(c), quiet_hours=[])

    before = _counts(Path(cfg.db_path))
    copy_path = make_copy(Path(cfg.db_path), ROOT / "data" / "_transition")
    # 不能改 cfg.data_dir 来隔离：thumbs_dir 是 data_dir 的派生属性，
    # 一改就找不到抓拍图，复核必然读到 0 帧（landing_check 踩过这个坑）。
    # 隔离靠两件事：所有写操作只拿传进去的 conn；dispatch_enabled=False
    # 让 _dispatch_async 那条会用 cfg.db_path 开新连接的旁路彻底不启动。
    # 跑完会核对真实库计数，见 main() 末尾。
    conn = db.open_db(str(copy_path))

    stub = (a.verdict, float(a.stub), a.visible) if a.stub is not None else None

    print("[副本] %s" % copy_path.name)
    print("[模式] %s\n" % ("桩化复核 %s %.2f visible=%s" % (a.verdict, a.stub, a.visible)
                           if stub else "真实云端复核（会花 token）"))

    ids = [int(x) for x in a.ids.split(",") if x.strip()]
    results = []
    for i, eid in enumerate(ids, 1):
        print("── [%d/%d] ev%d " % (i, len(ids), eid) + "─" * 46)
        info = KNOWN.get(eid)
        if info:
            print("   看图结论 : %s" % info[0])
            print("   依据     : %s" % info[1])
        r = run_one(conn, cfg, eid, stub)
        results.append(r)
        if r.get("error"):
            print("   [ERROR] %s" % r["error"])
            continue
        print("   端侧     : stage=%s score=%.3f trunk=%s up_ago=%sms  过渡态=%s"
              % (r["stage"], float(r["score"] or 0), r["trunk"], r["up_ago"],
                 "是" if r["is_transition"] else "否"))
        v = r["verdict"]
        if v:
            print("   云端复核 : %s %.2f  visible=%s  「%s」"
                  % (v["verdict"], v["conf"], v["visible"], v["reason"]))
        else:
            print("   云端复核 : 没跑（无 verdict）")
        print("   最终级别 : L%s  %s  延迟=%s  通知层级=%s"
              % (r["level"], r["rule_id"], "是" if r["deferred"] else "否",
                 r["tiers"] or "无"))
        print("   耗时     : %.0fms  mode=%s" % (r["latency_ms"], r["mode"]))
        print()

    # ---- 判定 ----
    print("=" * 64)
    ok = True
    checked = 0
    for r in results:
        if r.get("error"):
            ok = False
            continue
        if not r["is_transition"]:
            continue
        checked += 1
        v = r["verdict"] or {}
        vd, conf = v.get("verdict"), float(v.get("conf") or 0)
        expect_l2 = (vd == "fall" and conf >= 0.75)
        got_l2 = (r["level"] or 0) >= 2
        tag = "PASS" if expect_l2 == got_l2 else "FAIL"
        if tag == "FAIL":
            ok = False
        print("  [%s] ev%-5d 复核=%s %.2f → 期望 L%s，实得 L%s  %s"
              % (tag, r["id"], vd or "无", conf, "2" if expect_l2 else "1",
                 r["level"], r["rule_id"]))
        # 误报守门：这是本工具的重点
        if got_l2 and r["id"] in (912, 1264):
            print("         ⚠ 误报风险：ev%d 人工看图是「%s」，却被抬成 L2"
                  % (r["id"], KNOWN[r["id"]][0]))

    print()
    print("  过渡态样本 %d 条，%s" % (checked, "全部符合期望" if ok else "存在不符"))
    after = _counts(Path(config.load().db_path))
    same = (before == after)
    print("  真实库 %s  events=%d alerts=%d verdicts=%d"
          % ("未改动" if same else "**被改动了，立刻查**",
             after["events"], after["alerts"], after["verdicts"]))
    if not same:
        print("     跑前：%s" % before)
        ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
