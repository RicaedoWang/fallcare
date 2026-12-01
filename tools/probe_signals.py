# -*- coding: utf-8 -*-
"""探测 Agent 的上下文信号通道是否真的通。

背景（2026-12-01 实测）：
B2 之后 Agent 影响级别的唯一合法通道，是「提出一个能被 SQL 复现的 context 信号」。
但真实库 `alerts.context_signals` 一条都没有。到底是模型压根不提，
还是提了复核不过？这个工具就回答这一个问题。

它不碰真实库：先把库 VACUUM INTO 到副本，在副本上跑 triage，persist=False。
"""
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

# 与 server/agent.py 的常量保持一致；不一致会让「候选」和「复核」两套判据打架
WINDOW_S = getattr(agent_mod, "REPEAT_WINDOW_S", 600)
GAP_S = getattr(agent_mod, "REPEAT_SEG_GAP_S", 60)
UPRIGHT_MAX_MS = getattr(agent_mod, "REPEAT_UPRIGHT_MAX_MS", 120000)


def make_copy(db_path: Path, out_dir: Path) -> Path:
    """VACUUM INTO 副本。VACUUM INTO 不接受参数绑定，只能拼字符串。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / ("probe_%s.db" % time.strftime("%Y%m%d_%H%M%S"))
    if dst.exists():
        dst.unlink()
    src = sqlite3.connect(str(db_path))
    try:
        src.execute("VACUUM INTO '%s'" % str(dst).replace("'", "''"))
    finally:
        src.close()
    return dst


def repeat_candidates(conn, limit):
    """找出 SQL 层面完全够格 repeat_fall 的事件。

    判据照抄 agent._verify_signals：track 存在 + upright_ago_ms<=120s
    + 同 track 10 分钟内 >=2 个独立段（段间 >60s）。
    """
    rows = conn.execute(
        "SELECT id, received_at, track, upright_ago_ms, score FROM events "
        "WHERE type='fall' AND stage='confirmed' ORDER BY received_at").fetchall()
    out = []
    for r in rows:
        ua = r["upright_ago_ms"]
        if not isinstance(ua, (int, float)) or ua < 0 or ua > UPRIGHT_MAX_MS:
            continue
        same = [x for x in rows if x["track"] == r["track"]
                and r["received_at"] - WINDOW_S * 1000 <= x["received_at"] <= r["received_at"]]
        segs, prev = 0, None
        for x in same:
            if prev is None or (x["received_at"] - prev) > GAP_S * 1000:
                segs += 1
            prev = x["received_at"]
        if segs >= 2:
            out.append({"id": r["id"], "upright_ago_ms": int(ua), "segs": segs,
                        "track": r["track"], "score": r["score"]})
    return out[:limit] if limit else out


def run_one(conn, cfg_, eid, use_llm):
    t0 = time.time()
    res = agent_mod.triage_event(conn, cfg_, eid, use_llm=use_llm, persist=False)
    res["_elapsed_s"] = round(time.time() - t0, 1)
    return res


def main() -> int:
    ap = argparse.ArgumentParser(description="探测 Agent 上下文信号通道")
    ap.add_argument("--ids", help="逗号分隔的事件 id")
    ap.add_argument("--repeat", action="store_true", help="自动挑选够格 repeat_fall 的事件")
    ap.add_argument("--limit", type=int, default=3, help="最多跑几条（默认 3，控成本）")
    ap.add_argument("--no-llm", action="store_true", help="只跑规则版做对照")
    ap.add_argument("--json", action="store_true", help="输出完整 JSON")
    a = ap.parse_args()

    cfg_ = config.load()
    cfg_.ensure_dirs()
    copy_path = make_copy(Path(cfg_.db_path), ROOT / "data" / "_probe")
    # cfg_.db_path 是只读 property，改不了；隔离靠下面这个 conn 本身。
    # 已核对 triage_event / _auto_review / db.add_verdict 全程只吃传入的 conn，
    # 没有任何一处回头读 cfg_.db_path，所以副本是有效的。
    conn = db.open_db(str(copy_path))
    print("[副本] %s" % copy_path.name)

    if a.ids:
        ids = [int(x) for x in a.ids.split(",") if x.strip()]
        cands = [{"id": i} for i in ids]
    elif a.repeat:
        cands = repeat_candidates(conn, a.limit)
        print("[候选] SQL 够格 repeat_fall 共 %d 条" % len(cands))
    else:
        ap.print_help()
        return 1

    if not cands:
        print("没有候选。要么库里确实没有，要么判据和 agent.py 不同步。")
        return 0

    summary = []
    for c in cands:
        eid = c["id"]
        res = run_one(conn, cfg_, eid, use_llm=not a.no_llm)
        claimed = res.get("context_claimed") or []
        ver = res.get("context_verified") or {}
        passed = [s.get("signal") for s in (ver.get("signals") or [])]
        dropped = ver.get("dropped") or []
        print("\n#%d  %s  score=%s  up_ago=%sms%s" % (
            eid, res.get("stage"), res.get("score"),
            (c.get("upright_ago_ms") if "upright_ago_ms" in c else "-"),
            ("  segs=%d" % c["segs"]) if "segs" in c else ""))
        print("   级别 %s (%s)  模式=%s  耗时 %ss" % (
            res.get("rule_level"), res.get("rule_id"), res.get("mode"),
            res.get("_elapsed_s")))
        if res.get("error"):
            print("   !! %s" % res["error"])
        print("   模型提出 : %s" % (claimed if claimed else "[]  ← 一条都没提"))
        print("   复核通过 : %s" % (passed if passed else "[]"))
        if dropped:
            for d in dropped:
                print("   复核丢弃 : %-22s %s" % (d.get("signal"), d.get("why")))
        if res.get("level_raised_by_context"):
            print("   ★ 由信号抬级 : %s" % res["level_raised_by_context"])
        if res.get("scene"):
            print("   场景     : %s" % res["scene"])
        summary.append({"id": eid, "claimed": claimed, "passed": passed,
                        "dropped": [d.get("signal") for d in dropped],
                        "level": res.get("rule_level"),
                        "mode": res.get("mode")})
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=2, default=str))

    print("\n=== 汇总 ===")
    print("跑 %d 条：提了信号 %d 条，复核通过 %d 条，抬级 %d 条" % (
        len(summary),
        sum(1 for s in summary if s["claimed"]),
        sum(1 for s in summary if s["passed"]),
        sum(1 for s in summary if s["passed"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
