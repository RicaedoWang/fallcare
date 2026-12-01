#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
risk.py —— 危险程度分级（规则先行，模型兜底）

它解决什么问题
--------------
在此之前，"什么算 L2"写死在 `agent.py::rule_level()` 里，而且**只认跌倒**：
久卧、夜间离床、地面杂物全部落进 L0 记录，等于没有风险等级。
老师那句"还是说只是能识别危险程度"，问的就是这层缺位。

现在分级搬到 `data/risk_rules.json`，加一类风险只需要加一条 JSON，
不用改代码、不用重训模型。

三条设计原则
------------
1. **规则先行**：`classify()` 先跑，结论就是"底盘"。模型可以上调，但不能把
   高置信度确认跌倒降成"没事"——这条下限在 agent.py 里强制执行。
2. **不编数据**：档案里 age / alone 是 null 时，依赖它们的规则**不匹配**，
   而不是假设一个默认值。宁可少判一级，也不假装知道老人独居。
3. **可溯源**：每条结论都带 `rule_id` 与 `why`，写进 alerts 表。汇报时能指着说
   "这条 L2 是 R-FALL-HIGH 定的，因为 score 0.96 ≥ 0.85"。

用法
----
    from server import risk
    r = risk.classify({"type": "fall", "stage": "confirmed", "score": 0.96})
    # -> {"level": 2, "rule_id": "R-FALL-HIGH", "why": "...", "needs_review": False, ...}

    python -m server.risk --type fall --stage confirmed --score 0.96
    python -m server.risk --selftest
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent

# 夜间时段：22:00 - 06:00（左闭右开）。夜间离床这类规则用它。
NIGHT_RANGE = (22, 6)

_CACHE: dict = {"path": None, "mtime": None, "rules": None}


def rules_path(cfg=None) -> Path:
    d = Path(getattr(cfg, "data_dir", ROOT / "data"))
    return d / "risk_rules.json"


def load_rules(cfg=None) -> list:
    """读规则表。按 mtime 缓存，改完 JSON 不用重启服务。"""
    p = rules_path(cfg)
    if not p.exists():
        return []
    mtime = p.stat().st_mtime
    if _CACHE["path"] == str(p) and _CACHE["mtime"] == mtime:
        return _CACHE["rules"]
    raw = json.loads(p.read_text(encoding="utf-8"))
    rules = raw.get("rules", raw) if isinstance(raw, dict) else raw
    _CACHE.update({"path": str(p), "mtime": mtime, "rules": rules})
    return rules


def _hour_of(ev: dict) -> int:
    # BUG-062 同源：events.ts 是端侧开机计时（相对毫秒），当 epoch 用会算成 1970-01-01 08:04，
    # 于是「夜间」永远判成白天，R-FALL-NIGHT 之类的规则一次都命中不了。
    # 必须优先用主机收到时刻 received_at。
    ts = ev.get("received_at") or ev.get("ts")
    if not ts:
        return time.localtime().tm_hour
    return time.localtime(float(ts) / 1000).tm_hour


def is_night(ev: dict) -> bool:
    h = _hour_of(ev)
    a, b = NIGHT_RANGE
    return h >= a or h < b


def _match_stage(rule: dict, ev: dict) -> bool:
    want = rule.get("stage")
    if want is None:
        return True
    got = str(ev.get("stage") or "").lower()
    if isinstance(want, str):
        return got == want.lower()
    return got in {str(x).lower() for x in want}


def _match(rule: dict, ev: dict, profile: dict, verdict: dict | None,
           ctx: dict | None = None) -> tuple[bool, str]:
    """返回 (是否命中, 不命中的原因)。原因只用于自检，不进生产日志。"""
    t = str(ev.get("type") or "").lower()
    rt = str(rule.get("type") or "*").lower()
    if rt != "*" and rt != t:
        return False, "type %s≠%s" % (t, rt)
    if not _match_stage(rule, ev):
        return False, "stage 不符"

    # 上下文信号（2026-11-30）：Agent 观察到的、单条事件里没有的事实。
    # 设计约束：ctx 为 None 时这条分支必须直接不命中，保证「不传 context」的
    # 所有老调用行为与改造前逐字节一致——回归基线靠这一条守住。
    if "context" in rule:
        need = rule["context"]
        if isinstance(need, str):
            need = [need]
        got = {str(s.get("signal") or "").lower()
               for s in ((ctx or {}).get("signals") or [])
               if isinstance(s, dict)}
        missing = [str(n).lower() for n in need if str(n).lower() not in got]
        if missing:
            return False, "缺少上下文信号 %s" % ",".join(missing)

    score = float(ev.get("score") or 0.0)
    if "min_score" in rule and score < float(rule["min_score"]):
        return False, "score %.2f < %.2f" % (score, float(rule["min_score"]))
    if "max_score" in rule and score >= float(rule["max_score"]):
        return False, "score %.2f ≥ %.2f" % (score, float(rule["max_score"]))

    if "min_duration_s" in rule:
        dur = ev.get("duration_s")
        if dur is None:
            return False, "缺少 duration_s"
        if float(dur) < float(rule["min_duration_s"]):
            return False, "duration %.0fs 不足" % float(dur)

    # 时序证据 = 躯干实测横躺（2026-11-16，BUG-054 修）：不能用 fell_from_upright。
    # 教训：fell_from_upright 是「上电后是否直立过」的全局历史标记，跟当前这次
    # 动作无关——躺沙发的人几分钟前也站过，标记恒为 1，用它判「刚摔」必误报。
    # 真正能区分真摔 vs 躺沙发的，是 trunk_deg 有没有真实数值：真摔时端侧算出了
    # 躯干倾角（实测 76.9°/90°），躺沙发时关键点被靠背遮挡算不出（trunk=-1）。
    # 所以 temporal.min_trunk_deg 表达「端侧真的测到横躺了」，trunk=-1 直接不匹配。
    if "temporal" in rule:
        trunk = ev.get("trunk_deg")
        if not isinstance(trunk, (int, float)) or trunk < 0:
            return False, "躯干角未测出（trunk=%s），无横躺实测证据" % trunk
        min_trunk = float(rule["temporal"].get("min_trunk_deg", 45))
        if trunk < min_trunk:
            return False, "躯干角 %.1f° < %.1f°，未到横躺" % (trunk, min_trunk)

    # 「刚直立过」（2026-12-01 夜，配合 R-FALL-TRANSITION）。
    # upright_ago_ms 是端侧实测：这个人多少毫秒前还是站着的。
    # 它不是 fell_from_upright 那个全局历史标记——后者是「上电后站过没有」，
    # 躺沙发的人几分钟前也站过，恒为 1，毫无区分度（全库 957 条只有 1 和 NULL）。
    # 这里的语义是**本次动作**：ev2160 是 923 毫秒前直立、现在躯干 90°。
    # 所以：缺值 / -1（端侧没记录）/ 超过门槛 → 一律不命中，宁可漏配不可虚配。
    if "max_upright_ago_ms" in rule:
        ua = ev.get("upright_ago_ms")
        if not isinstance(ua, (int, float)) or ua < 0:
            return False, "无「多久前直立」实测（upright_ago=%s）" % ua
        if float(ua) > float(rule["max_upright_ago_ms"]):
            return False, "直立在 %.1fs 前，超过 %.1fs 门槛" % (
                float(ua) / 1000.0, float(rule["max_upright_ago_ms"]) / 1000.0)

    # 压级门槛（2026-11-30，配合 R-FALL-NOTFALL）：只有当端侧**没有**测得横躺时，
    # 「视觉复核判非跌倒」才允许把级别压下来。
    # 注意 trunk 为 None / 负数 时视为"没测到"，**放行**——这正是压级想要的；
    # 反过来，实测 ≥ 门槛说明人真的横着了，物理证据压倒单帧视觉，不许压。
    # 与 temporal.min_trunk_deg 是同一门槛的两面，改一个必须改另一个。
    if "max_trunk_deg" in rule:
        trunk = ev.get("trunk_deg")
        if isinstance(trunk, (int, float)) and trunk >= 0 and trunk >= float(rule["max_trunk_deg"]):
            return False, "躯干角 %.1f° ≥ %.1f°，有实测横躺证据，不许压级" % (
                float(trunk), float(rule["max_trunk_deg"]))

    if rule.get("night") and not is_night(ev):
        return False, "非夜间"

    if "min_age" in rule:
        age = (profile or {}).get("age")
        if age is None:
            return False, "档案无年龄（不编数据）"
        if float(age) < float(rule["min_age"]):
            return False, "年龄 %s < %s" % (age, rule["min_age"])

    if rule.get("alone_only"):
        alone = (profile or {}).get("alone")
        if alone is None:
            return False, "档案无独居信息（不编数据）"
        if not alone:
            return False, "非独居"

    if "verdict" in rule:
        v = (verdict or {}).get("verdict")
        if str(v or "").lower() != str(rule["verdict"]).lower():
            return False, "复核 verdict=%s 不符" % v
        conf = float((verdict or {}).get("confidence") or 0.0)
        if conf < float(rule.get("min_verdict_conf", 0.0)):
            return False, "复核置信度 %.2f 不足" % conf

    return True, ""


def classify(ev: dict, cfg=None, profile: dict | None = None,
             verdict: dict | None = None, context: dict | None = None) -> dict:
    """按规则表定级。永不抛异常——任何问题都退回 L0 + 明确原因。

    返回：
        level       0/1/2
        rule_id     命中的规则编号（写进 alerts.rule_id）
        rule_name   人话名字（写进看板/汇报）
        why         为什么定成这一级（写进 alerts.rule_why）
        playbook    该走哪套预案（dispatch 用它选文案与收件人）
        needs_review 定级前是否必须过一次视觉复核

    context（2026-11-30 新增）：Agent 提出、并经 SQL 复核通过的上下文信号，
    形如 {"signals": [{"signal": "repeat_fall", ...}], "dropped": [...]}。
    传 None 时行为与改造前完全一致——老调用点不用改。
    """
    fallback = {
        "level": 0, "rule_id": "R-NONE", "rule_name": "无规则可用",
        "why": "规则表为空或读取失败，按记录处理", "playbook": "log_only",
        "needs_review": False,
    }
    try:
        rules = load_rules(cfg)
    except Exception as e:
        fallback["why"] = "规则表读取失败：%s" % str(e)[:80]
        return fallback
    if not rules:
        return fallback

    for rule in rules:
        ok, _ = _match(rule, ev, profile or {}, verdict, context)
        if not ok:
            continue
        lv = int(rule.get("level", 0))
        return {
            "level": max(0, min(2, lv)),
            "rule_id": rule.get("id") or "R-UNKNOWN",
            "rule_name": rule.get("name") or rule.get("id") or "",
            "why": rule.get("why") or "",
            "playbook": rule.get("playbook") or "log_only",
            "needs_review": bool(rule.get("needs_review")),
        }
    return fallback


# ==========================================================================
# 自检（改动规则表后跑一遍，确认没人把等级改坏）
# ==========================================================================
CASES = [
    # (说明, 事件, 档案, 复核, 期望 level, 期望 rule_id)
    ("确认跌倒 0.96（快速通道）", {"type": "fall", "stage": "confirmed", "score": 0.96},
     {}, None, 2, "R-FALL-HIGH"),
    ("确认跌倒 0.72（快通道）", {"type": "fall", "stage": "confirmed", "score": 0.72},
     {}, None, 2, "R-FALL-HIGH"),
    ("确认跌倒 0.72 + 复核 fall 0.90", {"type": "fall", "stage": "confirmed", "score": 0.72},
     {}, {"verdict": "fall", "confidence": 0.90}, 2, "R-FALL-VISION"),
    # 2026-11-30 期望值修正：新增 R-FALL-NOTFALL 后，复核判 not_fall 且端侧没测得
    # 横躺的事件按误检处理只提醒（L1），不再因为 score≥0.55 直接 L2。
    # 这不是降标，是把"让模型压级"换成"规则表压级"——模型给不给 level 都不影响这一条。
    ("确认跌倒 0.72 + 复核 not_fall 0.88（未测横躺）", {"type": "fall", "stage": "confirmed", "score": 0.72},
     {}, {"verdict": "not_fall", "confidence": 0.88}, 1, "R-FALL-NOTFALL"),
    # 同一场景但端侧实测到横躺 76.9° → 物理证据压倒单帧视觉，NOTFALL 被挡，仍走 HIGH
    ("确认跌倒 0.72 + 复核 not_fall 0.88 + 躯干 76.9°", {"type": "fall", "stage": "confirmed", "score": 0.72,
     "trunk_deg": 76.9}, {}, {"verdict": "not_fall", "confidence": 0.88}, 2, "R-FALL-HIGH"),
    ("确认跌倒 0.44 + 复核 not_fall 0.88 + 躯干 -1", {"type": "fall", "stage": "confirmed", "score": 0.44,
     "trunk_deg": -1.0}, {}, {"verdict": "not_fall", "confidence": 0.88}, 1, "R-FALL-NOTFALL"),
    ("确认跌倒 0.40（低分走复核）", {"type": "fall", "stage": "confirmed", "score": 0.40},
     {}, None, 1, "R-FALL-MID"),
    ("确认跌倒 0.40 + 复核 fall 0.90", {"type": "fall", "stage": "confirmed", "score": 0.40},
     {}, {"verdict": "fall", "confidence": 0.90}, 2, "R-FALL-VISION"),
    ("确认跌倒 0.44 + 躯干实测 76.9°（真摔）", {"type": "fall", "stage": "confirmed", "score": 0.44,
     "trunk_deg": 76.9}, {}, None, 2, "R-FALL-TEMPORAL"),
    ("确认跌倒 0.44 + 躯干实测 90°（真摔躺平）", {"type": "fall", "stage": "confirmed", "score": 0.44,
     "trunk_deg": 90.0}, {}, None, 2, "R-FALL-TEMPORAL"),
    ("确认跌倒 0.44 + 躯干 -1（躺沙发，算不出）", {"type": "fall", "stage": "confirmed", "score": 0.44,
     "trunk_deg": -1.0}, {}, None, 1, "R-FALL-MID"),
    ("确认跌倒 0.44 + 躯干 30°（半躺，未横）", {"type": "fall", "stage": "confirmed", "score": 0.44,
     "trunk_deg": 30.0}, {}, None, 1, "R-FALL-MID"),
    ("疑似跌倒", {"type": "fall", "stage": "suspected", "score": 0.55}, {}, None, 1, "R-FALL-LOW"),
    # ---- R-FALL-TRANSITION（2026-12-01 夜，A 测试 ev2160 逼出来的）----
    # 形态固定用真样本的数值：trunk=90.0、up_ago=923、score=0.340（差 0.01 到阈值）。
    # 这条规则是「suspected 封顶 L1」的唯一例外，所以四个边界都要钉死：
    # 复核不到位不抬、物理证据不足不抬、时序不成立不抬。
    ("过渡态 + 复核 fall 0.90（真摔躺地）",
     {"type": "fall", "stage": "suspected", "score": 0.34, "trunk_deg": 90.0,
      "upright_ago_ms": 923}, {}, {"verdict": "fall", "confidence": 0.90},
     2, "R-FALL-TRANSITION"),
    ("过渡态 + 复核 fall 0.60（未过 0.75 门槛，不抬）",
     {"type": "fall", "stage": "suspected", "score": 0.34, "trunk_deg": 90.0,
      "upright_ago_ms": 923}, {}, {"verdict": "fall", "confidence": 0.60},
     1, "R-FALL-LOW"),
    ("过渡态 + 复核 not_fall 0.90（上床睡觉，不抬）",
     {"type": "fall", "stage": "suspected", "score": 0.34, "trunk_deg": 90.0,
      "upright_ago_ms": 923}, {}, {"verdict": "not_fall", "confidence": 0.90},
     1, "R-FALL-LOW"),
    ("疑似 + 躯干 90° 但 3 秒前才直立（超时序门槛，不送云端）",
     {"type": "fall", "stage": "suspected", "score": 0.34, "trunk_deg": 90.0,
      "upright_ago_ms": 3000}, {}, {"verdict": "fall", "confidence": 0.90},
     1, "R-FALL-LOW"),
    ("疑似 + 躯干 -1 + 刚直立（算不出横躺，不算物理证据）",
     {"type": "fall", "stage": "suspected", "score": 0.34, "trunk_deg": -1.0,
      "upright_ago_ms": 500}, {}, {"verdict": "fall", "confidence": 0.90},
     1, "R-FALL-LOW"),
    ("疑似 + 躯干 90° + up_ago=-1（端侧没记，不猜）",
     {"type": "fall", "stage": "suspected", "score": 0.34, "trunk_deg": 90.0,
      "upright_ago_ms": -1}, {}, {"verdict": "fall", "confidence": 0.90},
     1, "R-FALL-LOW"),
    ("确认跌倒 + 躯干 90° + 刚直立（confirmed 走 VISION/TEMPORAL，不占 transition）",
     {"type": "fall", "stage": "confirmed", "score": 0.40, "trunk_deg": 90.0,
      "upright_ago_ms": 800}, {}, None, 2, "R-FALL-TEMPORAL"),
    ("独居 78 岁 确认跌倒 0.40", {"type": "fall", "stage": "confirmed", "score": 0.40},
     {"age": 78, "alone": True}, None, 2, "R-FALL-ALONE-ELDER"),
    ("非独居 78 岁 确认跌倒 0.40", {"type": "fall", "stage": "confirmed", "score": 0.40},
     {"age": 78, "alone": False}, None, 1, "R-FALL-MID"),
    ("站立 0.95（presence 高分不是危险）", {"type": "presence", "score": 0.95}, {}, None, 0, "R-PRESENCE"),
    ("坐着 0.90", {"type": "sit", "score": 0.90}, {}, None, 0, "R-DEFAULT"),
    ("久卧 400 秒", {"type": "still", "duration_s": 400}, {}, None, 1, "R-STILL-LONG"),
    ("久卧 120 秒（不够久）", {"type": "still", "duration_s": 120}, {}, None, 0, "R-DEFAULT"),
    ("地面杂物 0.7", {"type": "clutter", "score": 0.70}, {}, None, 0, "R-CLUTTER"),
]


def selftest(cfg=None) -> int:
    bad = 0
    for name, ev, prof, verdict, want_lv, want_id in CASES:
        got = classify(ev, cfg=cfg, profile=prof, verdict=verdict)
        ok = got["level"] == want_lv and got["rule_id"] == want_id
        if not ok:
            bad += 1
        print("  [%s] %-28s -> L%d %-20s (期望 L%d %s)"
              % ("PASS" if ok else "FAIL", name, got["level"], got["rule_id"],
                 want_lv, want_id))
    # 夜间规则单独测：给它一个 23:30 的时间戳
    ev = {"type": "bed_exit", "ts": _ts_at(23, 30)}
    got = classify(ev, cfg=cfg)
    ok = got["rule_id"] == "R-BED-EXIT-NIGHT"
    print("  [%s] %-28s -> %s" % ("PASS" if ok else "FAIL", "夜间离床（23:30）", got["rule_id"]))
    if not ok:
        bad += 1
    ev2 = {"type": "bed_exit", "ts": _ts_at(14, 0)}
    got2 = classify(ev2, cfg=cfg)
    ok2 = got2["rule_id"] == "R-DEFAULT"
    print("  [%s] %-28s -> %s" % ("PASS" if ok2 else "FAIL", "白天离床（14:00）", got2["rule_id"]))
    if not ok2:
        bad += 1

    # 上下文信号（2026-11-30）：跨事件事实由 Agent 提出、经 SQL 复核后传进来。
    # 这里只验"规则表认不认这个事实"，验的是接线，不是 Agent 的判断力。
    ctx_ev = {"type": "fall", "stage": "confirmed", "score": 0.40}
    ctx_cases = [
        ("上下文 repeat_fall（复核通过）", {"signals": [{"signal": "repeat_fall", "segs": 2}]},
         2, "R-FALL-REPEAT"),
        ("上下文为空 dict", {},
         1, "R-FALL-MID"),
        ("上下文只有别的信号", {"signals": [{"signal": "scene_lie_on_floor", "trunk_deg": 45.3}]},
         1, "R-FALL-MID"),
        ("上下文传 None（老调用）", None,
         1, "R-FALL-MID"),
    ]
    for name, ctx, want_lv, want_id in ctx_cases:
        got = classify(ctx_ev, cfg=cfg, profile={}, verdict=None, context=ctx)
        ok = got["level"] == want_lv and got["rule_id"] == want_id
        print("  [%s] %-34s -> L%d %-20s (期望 L%d %s)"
              % ("PASS" if ok else "FAIL", name, got["level"], got["rule_id"],
                 want_lv, want_id))
        if not ok:
            bad += 1

    total = len(CASES) + 2 + len(ctx_cases)
    print("\n  合计 %d/%d 通过" % (total - bad, total))
    return 0 if bad == 0 else 1


def _ts_at(hour: int, minute: int) -> int:
    t = time.localtime()
    st = time.struct_time((t.tm_year, t.tm_mon, t.tm_mday, hour, minute, 0, 0, 0, -1))
    return int(time.mktime(st) * 1000)


def main() -> int:
    ap = argparse.ArgumentParser(description="危险程度分级（规则表驱动）")
    ap.add_argument("--type", default=None)
    ap.add_argument("--stage", default=None)
    ap.add_argument("--score", type=float, default=None)
    ap.add_argument("--duration", type=float, default=None, help="持续秒数（久卧类）")
    ap.add_argument("--age", type=int, default=None)
    ap.add_argument("--alone", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()

    if a.selftest or not a.type:
        print("规则表自检：")
        return selftest()

    ev = {"type": a.type, "score": a.score or 0.0, "ts": time.time() * 1000}
    if a.stage:
        ev["stage"] = a.stage
    if a.duration is not None:
        ev["duration_s"] = a.duration
    prof = {}
    if a.age is not None:
        prof["age"] = a.age
    if a.alone:
        prof["alone"] = True
    out = classify(ev, profile=prof)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
