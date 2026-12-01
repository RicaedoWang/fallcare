# -*- coding: utf-8 -*-
"""落地验收：端侧检测 + 云端复核兜底，整条链路是否真的接通。

要回答的是四个问题（而不是"代码写没写"）：

1. 中间档 confirmed（score<0.55）会不会**真的**过一遍云端复核？
2. 复核 + Agent 两条证据都指向"躺在家具上"时，会不会降 L1 并落上延迟？
3. 只凭复核一句 not_fall（Agent 没看到家具）时，会不会**错误地**降级？
   —— 这是 ev1270 的教训：画面只剩脚和拖鞋，复核判 not_fall 0.8，真摔被降级。
4. 高分 confirmed 与真摔样本，会不会被拖慢或延迟？（必须 L2 + 立即）

隔离措施（缺一条，验出来的结论就是假的）：
  - VACUUM INTO 副本，不碰真实库
  - dispatch_enabled=False：_dispatch_async 会 open_db(cfg.db_path) 打开真实库，
    不关掉就等于绕过副本写 deliveries（B4 污染的同一类陷阱）
  - merge_window_s=0 / false_alarm_suppress_s=0：历史 L2 会合并进来把级别抬回去，
    测出来的就不是这条事件自己的行为了（C2 实测踩过）

用法：
    python -u tools/landing_check.py --ids 1638,1761,1486,1270
    python -u tools/landing_check.py            # 自动挑四条
"""
import argparse
import csv
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server import agent as agent_mod          # noqa: E402
from server import config, db                  # noqa: E402

FAST = getattr(agent_mod, "FAST_L2_SCORE", 0.55)
STUB_MODE = False   # --stub-review 时置 True：复核结论是假的，不能再断言"复核跑过"


def make_copy(db_path: Path, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / ("landing_%s.db" % time.strftime("%Y%m%d_%H%M%S"))
    src = sqlite3.connect(str(db_path))
    try:
        src.execute("VACUUM INTO '%s'" % str(dst).replace("'", "''"))
    finally:
        src.close()
    return dst


def has_thumb(conn, eid, thumbs_dir: Path) -> bool:
    r = conn.execute("SELECT thumb_path FROM events WHERE id=?", (eid,)).fetchone()
    if not r or not r["thumb_path"]:
        return False
    return (thumbs_dir / Path(r["thumb_path"]).name).exists()


def pick_samples(conn, thumbs_dir: Path, limit_scan=400):
    rows = list(conn.execute(
        "SELECT id, score, stage FROM events WHERE type='fall' "
        "ORDER BY id DESC LIMIT ?", (limit_scan,)))
    mid = next((r["id"] for r in rows
                if r["stage"] == "confirmed" and float(r["score"] or 0) < FAST
                and has_thumb(conn, r["id"], thumbs_dir)), None)
    held = next((r["id"] for r in rows
                 if r["stage"] == "confirmed" and float(r["score"] or 0) < FAST
                 and has_thumb(conn, r["id"], thumbs_dir) and r["id"] != mid), None)
    high = next((r["id"] for r in rows
                 if r["stage"] == "confirmed" and float(r["score"] or 0) >= FAST
                 and has_thumb(conn, r["id"], thumbs_dir)), None)
    real = None
    csv_path = ROOT / "data" / "labels_done.csv"
    if csv_path.exists():
        with open(csv_path, encoding="utf-8-sig") as f:
            labeled = {int(r["event_id"]): r["label"] for r in csv.DictReader(f)}
        for r in rows:
            if labeled.get(r["id"]) == "real_fall" and has_thumb(conn, r["id"], thumbs_dir):
                real = r["id"]
                break
    return {"furniture": mid, "held": held, "high": high, "real": real}


def run_one(conn, cfg_, eid, role):
    t0 = time.time()
    res = agent_mod.triage_event(conn, cfg_, eid, use_llm=True, persist=True)
    res["_elapsed_s"] = round(time.time() - t0, 2)
    res["_role"] = role
    row = conn.execute(
        "SELECT id, level, deferred_until, context_signals, rule_id "
        "FROM alerts WHERE event_id=? ORDER BY id DESC LIMIT 1", (eid,)).fetchone()
    res["_alert"] = dict(row) if row else None
    v = conn.execute(
        "SELECT verdict, confidence, reviewer, raw FROM verdicts WHERE event_id=? "
        "ORDER BY id DESC LIMIT 1", (eid,)).fetchone()
    if v:
        v = dict(v)
        try:
            raw = json.loads(v.get("raw") or "{}")
            v["visible"] = raw.get("visible")
            v["reason"] = raw.get("reason")
        except ValueError:
            pass
    res["_verdict"] = v
    return res


def check(res) -> list:
    """级别以 alerts 表为准，不信内存里的返回值。"""
    role = res["_role"]
    alert = res.get("_alert") or {}
    lv = alert.get("level")
    du = alert.get("deferred_until")
    cs = alert.get("context_signals") or ""
    try:
        payload = json.loads(cs) if cs else {}
    except ValueError:
        payload = {}
    names = [s.get("signal") for s in (payload.get("signals") or [])
             if isinstance(s, dict)]
    v = res.get("_verdict") or {}
    out = []

    def vline():
        return ("verdict=%s conf=%s visible=%s"
                % (v.get("verdict"), v.get("confidence"), v.get("visible"))
                if v else "_auto_review 没执行")

    if role in ("furniture", "mid", "held"):
        furniture = "scene_lie_on_furniture" in names
        if STUB_MODE:
            out.append(("复核结论(固定)", True, "stub not_fall → 只验闸门"))
        else:
            out.append(("云端复核跑过", bool(v), vline()))
        if furniture:
            out.append(("躺家具 → L1", lv == 1, "alerts.level=%s rule=%s"
                        % (lv, alert.get("rule_id"))))
            out.append(("躺家具 → 延迟", bool(du) and int(du) > db.now_ms(),
                        "deferred_until=%s" % du))
        else:
            out.append(("未确认躺家具 → 维持 L2", lv == 2 and not du,
                        "alerts.level=%s deferred=%s 信号=%s"
                        % (lv, du, names or "无")))
    elif role == "high":
        out.append(("高分不降级", lv == 2, "alerts.level=%s" % lv))
        out.append(("不延迟", not du, "deferred_until=%s" % du))
    elif role == "real":
        out.append(("真摔保持 L2", lv == 2, "alerts.level=%s rule=%s"
                    % (lv, alert.get("rule_id"))))
        out.append(("真摔不延迟", not du, "deferred_until=%s" % du))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="落地验收：端侧 + 云端复核")
    ap.add_argument("--ids",
                    help="按 furniture,held,high,real 顺序给四个 id")
    ap.add_argument("--stub-review", type=float, metavar="CONF",
                    help="把复核结论固定成 not_fall(CONF)，专门验双证据闸与延迟")
    a = ap.parse_args()

    global STUB_MODE
    cfg_ = config.load()
    cfg_.ensure_dirs()
    cfg_.dispatch_enabled = False                 # 防止写穿到真实库
    cfg_.merge_window_s = 0                       # 只测这条事件自己的行为
    cfg_.false_alarm_suppress_s = 0

    # 静默时段（档案里 22:30~06:30）会让 L1 直接不发，延迟逻辑就永远测不到。
    # 这是设计如此，不是 bug；验收只测"延迟"这一层，所以把 quiet_hours 摘掉。
    _orig_profile = agent_mod.load_profile

    def _no_quiet(c):
        p = dict(_orig_profile(c))
        p["quiet_hours"] = []
        return p

    agent_mod.load_profile = _no_quiet
    print("[提示] 已忽略 quiet_hours（否则夜间 L1 直接不发，测不到延迟）")

    if a.stub_review:
        conf = float(a.stub_review)
        STUB_MODE = True

        def _stub(conn, c, ev, write=True):
            return {"verdict": "not_fall", "confidence": conf,
                    "visible": "full",
                    "reason": "stub：固定 not_fall %.2f" % conf,
                    "trajectory": "upright", "frames_used": 0,
                    "model": "stub", "latency_ms": 0}

        agent_mod._auto_review = _stub
        print("[提示] 复核结论被固定为 not_fall %.2f（只验闸门与延迟，不验模型）" % conf)

    copy_path = make_copy(Path(cfg_.db_path), ROOT / "data" / "_landing")
    conn = db.open_db(str(copy_path))
    prof = _orig_profile(cfg_)
    print("[副本] %s" % copy_path.name)
    print("[配置] %s / %s岁 / 独居=%s  延迟=%ss  投递=关  合并=关"
          % (prof.get("name"), prof.get("age"), prof.get("alone"),
             getattr(cfg_, "defer_furniture_s", 0)))

    if a.ids:
        ids = [int(x) for x in a.ids.split(",") if x.strip()]
        roles = ["furniture", "held", "high", "real"]
        picks = dict(zip(roles, ids))
    else:
        picks = pick_samples(conn, cfg_.thumbs_dir)

    print("[样本] %s" % picks)
    if not any(picks.values()):
        print("挑不到样本")
        return 1

    all_ok = True
    for role in ("furniture", "held", "high", "real"):
        eid = picks.get(role)
        if not eid:
            print("\n== %s：无样本，跳过 ==" % role)
            continue
        ev = conn.execute("SELECT id, score, trunk_deg, stage FROM events WHERE id=?",
                          (eid,)).fetchone()
        print("\n== %s  ev#%d  score=%s trunk=%s =="
              % (role, eid, ev["score"], ev["trunk_deg"]))
        try:
            res = run_one(conn, cfg_, eid, role)
        except Exception as e:
            print("   !! 跑挂了 %s: %s" % (type(e).__name__, e))
            all_ok = False
            continue
        print("   模式=%s 耗时=%ss 规则=%s"
              % (res.get("mode"), res.get("_elapsed_s"), res.get("rule_id")))
        if res.get("scene"):
            print("   场景=%s" % res["scene"])
        if res.get("notfall_held"):
            print("   维持级别：%s" % res.get("notfall_held_why"))
        if res.get("error"):
            print("   !! %s" % res["error"])
        for name, ok, why in check(res):
            if not ok:
                all_ok = False
            print("   [%s] %-20s %s" % ("PASS" if ok else "FAIL", name, why))

    print("\n=== 判定：%s ===" % ("全部通过" if all_ok else "有 FAIL，见上"))
    return 0 if all_ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
