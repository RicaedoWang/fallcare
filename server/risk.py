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


def _match(rule: dict, ev: dict, profile: dict, verdict: dict | None) -> tuple[bool, str]:
    """返回 (是否命中, 不命中的原因)。原因只用于自检，不进生产日志。"""
    t = str(ev.get("type") or "").lower()
    rt = str(rule.get("type") or "*").lower()
    if rt != "*" and rt != t:
        return False, "type %s≠%s" % (t, rt)
    if not _match_stage(rule, ev):
        return False, "stage 不符"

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
             verdict: dict | None = None) -> dict:
    """按规则表定级。永不抛异常——任何问题都退回 L0 + 明确原因。

    返回：
        level       0/1/2
        rule_id     命中的规则编号（写进 alerts.rule_id）
        rule_name   人话名字（写进看板/汇报）
        why         为什么定成这一级（写进 alerts.rule_why）
        playbook    该走哪套预案（dispatch 用它选文案与收件人）
        needs_review 定级前是否必须过一次视觉复核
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
        ok, _ = _match(rule, ev, profile or {}, verdict)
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
    ("确认跌倒 0.72 + 复核 not_fall 0.88", {"type": "fall", "stage": "confirmed", "score": 0.72},
     {}, {"verdict": "not_fall", "confidence": 0.88}, 2, "R-FALL-HIGH"),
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

    total = len(CASES) + 2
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
