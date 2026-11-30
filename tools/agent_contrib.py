#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent_contrib.py —— Agent 贡献度统计（B3）。

为什么要这个脚本
----------------
改完 B2 之后，Agent 不再输出级别，所以「它到底有没有用」不能靠嘴说，
也不能用一个拿不到非零数字的公式糊过去。这里给三个能直接算出来的数：

  1. 场景描述覆盖率  scene 非空且不是「无画面」的告警占比
                    —— 规则表只会输出 R-FALL-ALONE-ELDER，说不出"画面全黑"
  2. 叙述可用率      reason 不是规则模板句的告警占比（即真的由模型写了话）
  3. agent_delta     级别被 Agent 改变过的条数。独居住户上结构上恒为 0，
                     这里如实报出来，不修饰。

为什么需要 --build-sample
------------------------
真实库里 951 条历史告警都是 B2 之前产生的，context_signals 全为 NULL，
直接统计只会得到一片"未覆盖"。所以先用样本库把新链路跑一遍（会调 LLM，花钱），
再在样本库上统计。样本库是 VACUUM INTO 出来的副本，且强制 dispatch_enabled=False，
**绝不会真的发短信**。

用法
----
    # 1) 造样本并统计（10 条，约 1~2 分钟，成本约 ¥0.1）
    python -u tools/agent_contrib.py --build-sample 10

    # 2) 直接统计某个库（例如线上跑过一段时间之后）
    python -u tools/agent_contrib.py --db data/fallcare.db

    # 3) 指定事件（可复现）
    python -u tools/agent_contrib.py --ids 1265,1239,908
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 规则兜底的模板句。reason 落成这三句之一，说明这句话不是模型写的。
FALLBACK_REASONS = {
    "已记录，无需打扰",
    "疑似跌倒，建议看一眼画面",
    "确认跌倒，请立即联系住户",
}
# 快通道也写模板句（"确认跌倒，置信度 0.57"），它不是模型写的，同样不算"可用叙述"。
FASTPATH_PREFIXES = ("确认跌倒，置信度", "规则兜底：")
NO_SCENE_MARKS = {"", "无画面", "无", "none", "null"}


def is_template_reason(reason: str) -> bool:
    reason = (reason or "").strip()
    if not reason or reason in FALLBACK_REASONS:
        return True
    return any(reason.startswith(p) for p in FASTPATH_PREFIXES)


def pick_ids(conn, n: int) -> list:
    """挑样本：覆盖 not_fall / 高置信 / 实测横躺 三类，尽量均匀取。

    不随机取的原因：随机 10 条里可能一条 not_fall 都没有，
    那样叙述可用率的分母就偏了，指标看着好看但没意义。
    """
    buckets = [
        # 复核判 not_fall、端侧没测得横躺（最考验场景语义：沙发 vs 地板）
        ("SELECT e.id FROM events e JOIN verdicts v ON v.event_id=e.id "
         "WHERE e.type='fall' AND e.stage='confirmed' AND v.verdict='not_fall' "
         "AND (e.trunk_deg IS NULL OR e.trunk_deg < 0) AND e.thumb_path IS NOT NULL "
         "ORDER BY e.id DESC"),
        # 端侧实测横躺（真摔，场景应报"地面"）
        ("SELECT id FROM events WHERE type='fall' AND stage='confirmed' "
         "AND trunk_deg >= 45 AND thumb_path IS NOT NULL ORDER BY id DESC"),
        # 高置信快通道之外、且没有复核记录的（走完整 agent 路径）
        ("SELECT id FROM events WHERE type='fall' AND stage='confirmed' "
         "AND score >= 0.55 AND thumb_path IS NOT NULL "
         "AND id NOT IN (SELECT event_id FROM verdicts) ORDER BY id DESC"),
    ]
    per = max(1, n // len(buckets))
    ids = []
    for sql in buckets:
        picked = 0
        for r in conn.execute(sql).fetchall():
            eid = int(r[0])
            if eid in ids:
                continue
            ids.append(eid)
            picked += 1
            if picked >= per:
                break
    return ids[:n]


def build_sample(src: Path, sample: Path, n: int, ids_arg: str | None) -> list:
    """在副本上跑一遍新链路，返回跑过的事件 id 列表。"""
    from server import agent, config, db

    if sample.exists():
        sample.unlink()
    sqlite3.connect(str(src)).execute("VACUUM INTO '%s'" % str(sample).replace("'", "''"))
    print("样本库: %s" % sample)

    cfg = config.load()
    cfg.ensure_dirs()
    cfg.dispatch_enabled = False        # 关键：绝不让样本跑出真短信
    # 采样时必须关掉合并与误报隔离。否则 9 条事件里同一 track 的会被合并成 1 条，
    # 场景覆盖率的样本量直接塌到 1/9——那是采样方法的错，不是 Agent 的错。
    cfg.merge_window_s = 0
    cfg.false_alarm_suppress_s = 0
    conn = db.open_db(str(sample))
    try:
        watermark = int(conn.execute("SELECT COALESCE(MAX(id),0) FROM alerts").fetchone()[0])
        ids = ([int(x) for x in ids_arg.split(",") if x.strip()]
               if ids_arg else pick_ids(conn, n))
        print("样本事件: %s" % ids)
        print()
        for eid in ids:
            r = agent.triage_event(conn, cfg, eid, use_llm=True, persist=True)
            print("  ev%-5s L%s %-22s mode=%-9s delta=%-2s %sms" % (
                eid, r.get("level"), r.get("rule_id") or "-", r.get("mode") or "-",
                "+1" if r.get("level_raised_by_context") else "0",
                r.get("latency_ms")))
        # 记水位线：统计时只算这批新产生的告警，历史 951 条不进分母。
        meta = Path(str(sample) + ".json")
        meta.write_text(json.dumps({"watermark": watermark, "ids": ids},
                                   ensure_ascii=False), encoding="utf-8")
        return ids
    finally:
        conn.close()


def report(db_path: Path) -> int:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT a.id, a.event_id, a.level, a.rule_id, a.reason, a.agent_delta, "
            "       a.context_signals, e.stage "
            "FROM alerts a LEFT JOIN events e ON e.id = a.event_id "
            "ORDER BY a.id").fetchall()
    finally:
        conn.close()

    # 水位线：样本模式下只统计本次新产生的告警。否则历史上 951 条 B2 之前的告警
    # 会把"叙述可用率"的分母撑大，算出来的数好看但和 Agent 没关系。
    meta_path = Path(str(db_path) + ".json")
    watermark, scoped_note = 0, "全库（含 B2 之前的历史告警，仅供粗略参考）"
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            watermark = int(meta.get("watermark") or 0)
            scoped_note = "本次样本（alert.id > %d）" % watermark
        except Exception:
            pass

    total = len(rows)
    scope = [r for r in rows if int(r["id"] or 0) > watermark]
    lv_pos = [r for r in scope if (r["level"] or 0) > 0]
    lv0 = [r for r in scope if (r["level"] or 0) == 0]
    b2 = [r for r in scope if r["context_signals"]]

    def parse(raw):
        try:
            d = json.loads(raw or "{}")
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    scene_ok = 0
    scene_missing = 0
    for r in b2:
        scene = str(parse(r["context_signals"]).get("scene") or "").strip()
        if scene.lower() in NO_SCENE_MARKS:
            scene_missing += 1
        else:
            scene_ok += 1

    # 叙述可用率只在「Agent 真的跑过」的告警上算（带 context_signals 的那批）。
    # 快通道和纯规则路径本来就没人写话，把它们算进分母等于稀释指标、自己骗自己。
    agent_ran = [r for r in b2 if (r["level"] or 0) > 0]
    narrative_ok = 0
    narrative_tpl = 0
    for r in agent_ran:
        if is_template_reason(str(r["reason"] or "")):
            narrative_tpl += 1
        else:
            narrative_ok += 1

    delta_hit = [r for r in scope if (r["agent_delta"] or 0) != 0]
    sig_ok = sum(len((parse(r["context_signals"]).get("signals") or [])) for r in scope)
    sig_drop = sum(len((parse(r["context_signals"]).get("dropped") or [])) for r in scope)

    def pct(a, b):
        return "-" if b == 0 else "%.1f%%" % (100.0 * a / b)

    print()
    print("=== Agent 贡献度 ===")
    print("  库                  : %s" % db_path)
    print("  统计范围            : %s" % scoped_note)
    print("  告警总数（全库）    : %d" % total)
    print("  范围内的告警        : %d（level>0: %d，L0 占位: %d）"
          % (len(scope), len(lv_pos), len(lv0)))
    print("  Agent 实际执行覆盖  : %d/%d = %s  <- 快通道与纯规则路径不跑模型"
          % (len(b2), len(scope), pct(len(b2), len(scope))))
    print()
    print("  场景描述覆盖率      : %d/%d = %s" % (scene_ok, len(b2), pct(scene_ok, len(b2))))
    print("     （分母 = Agent 跑过、且带 context_signals 的告警）")
    print("  叙述可用率          : %d/%d = %s" % (narrative_ok, len(agent_ran),
                                                 pct(narrative_ok, len(agent_ran))))
    print("     （分母 = Agent 跑过且 level>0 的告警；模板句与快通道句不算）")
    print("  agent_delta != 0    : %d 条" % len(delta_hit))
    print("  复核通过/被丢弃信号 : %d / %d" % (sig_ok, sig_drop))
    print()
    if scope:
        print("  %-8s %-4s %-22s %-6s %-9s %s" % (
            "alert", "L", "rule", "delta", "mode", "scene / narrative"))
        for r in scope:
            d = parse(r["context_signals"])
            tag = (str(d.get("scene") or "-"))[:34] or "-"
            print("  %-8s %-4s %-22s %-6s %-9s %s" % (
                "#%s" % r["id"], r["level"], r["rule_id"] or "-",
                r["agent_delta"] if r["agent_delta"] is not None else "-",
                "agent" if d else "rule", tag))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Agent 贡献度统计（B3）")
    ap.add_argument("--db", default="data/fallcare.db", help="要统计的库")
    ap.add_argument("--build-sample", type=int, default=0,
                    help="先造样本：复制库并跑 N 条新链路（会调 LLM，花钱）")
    ap.add_argument("--ids", default=None, help="指定事件 id，逗号分隔（可复现）")
    ap.add_argument("--sample-db", default="data/_contrib_sample.db")
    a = ap.parse_args()

    db_path = Path(a.db)
    if a.build_sample or a.ids:
        src = Path(a.db)
        sample = Path(a.sample_db)
        build_sample(src, sample, max(1, a.build_sample), a.ids)
        db_path = sample

    if not db_path.exists():
        print("库不存在: %s" % db_path)
        return 1
    return report(db_path)


if __name__ == "__main__":
    raise SystemExit(main())
