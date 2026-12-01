#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""playbook_smoke.py —— BUG-069 验收（同住人员漏收 L2）

复现 2026-12-01 C2 实测里 alert#975 / #978 的故障现场：

  1. 一条 suspected 事件先建了 L1 告警，按 `fall_suspected` 投给 child
  2. 几十秒后同 track 来了 confirmed，合并且级别升到 L2
  3. 但 event_id 被改成最新那条（suspected），`pick_playbook` 拿到
     stage=suspected → 匹配到 `fall_suspected`（收件人只有 child）
  4. 且合并后直接 return，不重新投递
  → livein（同住、最能第一时间到现场的人）一次都没收到

验收四条：
  A. 级别 >= 2 时，pick_playbook 不会被 stage 拉回 L1 的温和预案
  B. L1 → L2 合并抬级后，自动补投 livein
  C. 已经收到过的 child 不再重复打扰
  D. 老调用（不传 only_missing）行为与改动前一致

只跑副本：数据目录指到 data/_p0，绝不碰真实库。

用法
----
    D:\\anaconda\\envs\\fallcare\\python.exe tools/playbook_smoke.py
"""

from __future__ import annotations

import json
import shutil
import sys
import time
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
    dst = ROOT / "data" / "_p0"
    dst.mkdir(parents=True, exist_ok=True)
    for name in ("contacts.json", "playbooks.json", "risk_rules.json"):
        src = ROOT / "data" / name
        if src.exists():
            shutil.copy2(src, dst / name)
    # 静默时段会拦掉 L1 投递，测试要稳定就必须关掉它（否则 22:30 之后跑会假失败）
    prof = {}
    src = ROOT / "data" / "profile.json"
    if src.exists():
        prof = json.loads(src.read_text(encoding="utf-8"))
    prof["quiet_hours"] = []
    (dst / "profile.json").write_text(json.dumps(prof, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
    dbp = dst / "fallcare.db"
    if dbp.exists():
        dbp.unlink()
    cfg = config.load()
    cfg.data_dir = dst
    cfg.logs_dir = dst / "logs"
    cfg.dispatch_enabled = True
    cfg.defer_furniture_s = 0          # 这一轮只验合并补投，不掺延迟
    cfg.merge_window_s = 300
    cfg.ensure_dirs()
    return cfg


_SEQ = [0]


def new_event(conn, sid, track: int, stage: str, score: float) -> int:
    _SEQ[0] += 1
    ev = {"type": "fall", "stage": stage, "score": score, "p_fall": score,
          "trunk_deg": -1, "head_below_hip": 0, "leg_ext": 0, "frames": 2,
          "track": track, "seq": _SEQ[0], "dev": "k230d", "ts": 1000,
          "bbox": [10, 10, 200, 150]}
    ok, eid = db.insert_event(conn, sid, ev, source="playbook_smoke")
    if not ok:
        raise RuntimeError("插入事件失败：%s" % (eid,))
    return int(eid)


def tiers_of(conn, aid):
    return [(d["tier"], d["status"]) for d in db.deliveries_for_alert(conn, aid)]


def wait_deliveries(conn, aid, expect_tier=None, timeout=15.0):
    """投递在后台线程里跑，等它落地。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        rows = db.deliveries_for_alert(conn, aid)
        if expect_tier is None:
            if rows:
                return [dict(r) for r in rows]
        elif any(r["tier"] == expect_tier for r in rows):
            return [dict(r) for r in rows]
        time.sleep(0.2)
    return [dict(r) for r in db.deliveries_for_alert(conn, aid)]


def main() -> int:
    cfg = make_env()
    conn = db.open_db(cfg.db_path)
    sid = db.start_session(conn, "P0", 921600, "test")
    n_pb = dispatch.ensure_playbooks(conn, cfg)
    print("副本库 %s / 预案 %d 条\n" % (cfg.db_path, n_pb), flush=True)

    # ---------------- A. 预案匹配 ----------------
    print("[A] pick_playbook：级别 >= 2 不许被 stage 拉回温和预案", flush=True)
    for stage, lv, want in (("suspected", 2, "fall_confirmed_high"),
                            ("confirmed", 2, "fall_confirmed_high"),
                            ("uncertain", 2, "fall_confirmed_high"),
                            ("confirmed", 1, "fall_confirmed_high"),
                            ("suspected", 1, "fall_suspected")):
        pb = db.pick_playbook(conn, "fall", stage, lv)
        got = pb["id"] if pb else None
        # L1 + confirmed 时 fall_confirmed_high 的 min_level=2 不满足，应该落到 fall_suspected
        if lv == 1:
            ok = got in ("fall_suspected", "generic_alert", "still_long")
        else:
            ok = got == want
        check("stage=%-10s level=%d -> %s" % (stage, lv, got), ok,
              "" if ok else "期望 %s" % want)

    # ---------------- B / C. 合并抬级补投 ----------------
    print("\n[B] L1(suspected) 先投 child，合并抬到 L2 后必须补投 livein", flush=True)
    e1 = new_event(conn, sid, track=7, stage="suspected", score=0.32)
    a1 = agent._emit_alert(conn, cfg, {"id": e1, "type": "fall", "stage": "suspected",
                                      "score": 0.32, "track": 7},
                          1, "建议看一眼画面", "疑似跌倒，建议看一眼画面",
                          info={}, rule={"rule_id": "R-FALL-LOW", "why": "suspected"},
                          context_signals=None, agent_delta=0)
    d1 = wait_deliveries(conn, a1)
    tiers1 = [d["tier"] for d in d1]
    check("首投只有 child（L1 的温和流程）", tiers1 == ["child"], "实际 %s" % tiers1)
    check("首投时 livein 一条都没有", "livein" not in tiers1)

    e2 = new_event(conn, sid, track=7, stage="confirmed", score=0.36)
    info2 = {}
    a2 = agent._emit_alert(conn, cfg, {"id": e2, "type": "fall", "stage": "confirmed",
                                      "score": 0.36, "track": 7},
                          2, "立即联系住户", "确认跌倒，请立即联系住户",
                          info=info2,
                          rule={"rule_id": "R-FALL-ALONE-ELDER", "why": "独居高龄"},
                          context_signals=None, agent_delta=0)
    check("合并到了同一条告警", a2 == a1, "alert#%s -> #%s" % (a1, a2))
    check("级别已升到 L2",
          int(conn.execute("SELECT level FROM alerts WHERE id=?", (a1,)).fetchone()[0]) == 2)
    check("info 标记了补投", info2.get("re_dispatched") is True, str(info2))

    d2 = wait_deliveries(conn, a1, expect_tier="livein")
    tiers2 = [d["tier"] for d in d2]
    check("★ livein 补投到位", "livein" in tiers2, "全部投递 %s" % tiers2)
    check("child 没有被重复打扰（只 1 条）",
          tiers2.count("child") == 1, "child 出现 %d 次" % tiers2.count("child"))
    check("补投用的是 L2 预案",
          any(d["playbook_id"] == "fall_confirmed_high"
              for d in db.deliveries_for_alert(conn, a1)),
          "playbooks=%s" % [d["playbook_id"] for d in db.deliveries_for_alert(conn, a1)])

    # ---------------- D. 老调用行为不变 ----------------
    print("\n[D] 不传 only_missing 时，幂等行为与改动前一致", flush=True)
    r = dispatch.dispatch(conn, cfg, a1)
    check("重复 dispatch 仍然被幂等挡掉",
          bool(r.get("skipped")), r.get("skipped"))
    before = len(db.deliveries_for_alert(conn, a1))
    dispatch.dispatch(conn, cfg, a1, only_missing=True)
    after = len(db.deliveries_for_alert(conn, a1))
    check("only_missing 对已投满的告警不新增投递", after == before,
          "%d -> %d" % (before, after))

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
