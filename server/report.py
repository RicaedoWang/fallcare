#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
report.py —— 日报 / 月报（T-806）

为什么数字必须由 SQL 算、模型只负责写话
----------------------------------------
让模型"总结一下今天的情况"，它一定会顺手编数字。不是它坏，是它的工作方式就是
生成"看起来对的文本"。而日报里的数字是要给家属看、给老师核的，编一个就是事故。

所以这里切成两段，中间用一道硬校验隔开：

    SQL 算出 metrics  ──►  模型只基于 metrics 写话  ──►  校验摘要里的数字是否都在 metrics 里
                                                              │
                                              不在 ──► 重试一次 ──► 还不在 ──► 退回模板（零模型）

退到模板不是失败，是保底：模板的每个数字都是 metrics 直接填的，永远对得上。
宁可读起来生硬一点，也不能让日报出现一个查无出处的数字。

`verify` 字段会标明这份摘要是怎么来的：
    ok        模型写的，数字全部可溯源
    mismatch  模型写的，但有数字对不上（已附可疑数字，供排查）
    template  模型没用上或校验不过，用了模板

用法
----
    from server import report
    report.generate(conn, cfg, period="day")          # 生成昨天
    python -m server.report --period day --print      # 命令行看一份
    python -m server.report --selftest                # 自测校验逻辑
"""

from __future__ import annotations

import json
import re
import time
from datetime import date as _date, datetime, timedelta

DAY_MS = 24 * 3600 * 1000

# 摘要里允许出现、但不必在 metrics 里对上的小整数。
# 它们是「一条」「两次」这类量词，卡太死会把好句子误判成编数。
_QUANTIFIER_OK = {0, 1, 2, 3}

# 事件类型的中文叫法。模板摘要直接拼这个，避免日报里冒出「fall 12 条」这种半截话。
_TYPE_CN = {
    "fall": "跌倒", "sit": "久坐", "still": "长时间静止", "bed_exit": "离床",
    "presence": "有人活动", "noise": "异响", "clutter": "地面杂物",
    "walk": "走动", "unknown": "未分类",
}


def type_cn(t: str) -> str:
    return _TYPE_CN.get(t, t or "未分类")

_NUM_RE = re.compile(r"\d+(?:\.\d+)?")

SYSTEM_PROMPT = (
    "你是家庭看护系统的日报撰写员。你的读者是住户的子女，他们不在老人身边。"
    "只输出一段中文正文，不要标题、不要列表、不要 markdown。"
)

USER_TEMPLATE = (
    "下面是一天的统计指标，JSON 格式：\n{metrics}\n\n"
    "请写一段 120 字以内的日报，告诉家属这一天家里发生了什么、系统做了什么。\n"
    "硬性要求，违反即作废：\n"
    "1. 只能使用上面 JSON 里出现过的数字，一个都不许自己算、自己推、自己估；\n"
    "2. 不要写日期和时间点（外层已有）；\n"
    "3. 不要用「显著」「大幅」「明显」这类没有依据的形容词；\n"
    "4. 如果事件总数为 0，就直说今天没有异常，不要编。\n"
)


# --------------------------------------------------------------------------
# 时间区间
# --------------------------------------------------------------------------
def day_range(day: _date = None) -> tuple:
    """某一天 [00:00, 次日 00:00) 的毫秒区间。默认昨天——日报报的是已过完的一天。"""
    if day is None:
        day = _date.today() - timedelta(days=1)
    start = datetime.combine(day, datetime.min.time())
    end = start + timedelta(days=1)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000), day.isoformat()


def month_range(day: _date = None) -> tuple:
    """某个月 [1 号, 次月 1 号) 的毫秒区间。默认上个月。"""
    if day is None:
        day = _date.today().replace(day=1) - timedelta(days=1)   # 上月最后一天
    first = day.replace(day=1)
    nxt = (first + timedelta(days=32)).replace(day=1)
    return (int(datetime.combine(first, datetime.min.time()).timestamp() * 1000),
            int(datetime.combine(nxt, datetime.min.time()).timestamp() * 1000),
            first.strftime("%Y-%m"))


# --------------------------------------------------------------------------
# 指标：全部 SQL
# --------------------------------------------------------------------------
def compute_metrics(conn, start_ts: int, end_ts: int, period: str = "day") -> dict:
    """把一个时间区间内的事实全部算成数字。这里不出现任何模型。"""
    q = lambda sql, *a: conn.execute(sql, a).fetchone()

    ev_total = q("SELECT COUNT(*) c FROM events WHERE received_at>=? AND received_at<?",
                 start_ts, end_ts)["c"]
    by_type = {r["type"] or "unknown": r["c"] for r in conn.execute(
        "SELECT type, COUNT(*) c FROM events WHERE received_at>=? AND received_at<?"
        " GROUP BY type ORDER BY c DESC", (start_ts, end_ts))}
    by_stage = {r["stage"] or "unknown": r["c"] for r in conn.execute(
        "SELECT stage, COUNT(*) c FROM events WHERE received_at>=? AND received_at<?"
        " GROUP BY stage", (start_ts, end_ts))}
    tracks = q("SELECT COUNT(DISTINCT track) c FROM events"
               " WHERE received_at>=? AND received_at<? AND track IS NOT NULL",
               start_ts, end_ts)["c"]

    al_total = q("SELECT COUNT(*) c FROM alerts WHERE created_at>=? AND created_at<?",
                 start_ts, end_ts)["c"]
    by_level = {str(r["level"]): r["c"] for r in conn.execute(
        "SELECT level, COUNT(*) c FROM alerts WHERE created_at>=? AND created_at<?"
        " GROUP BY level", (start_ts, end_ts))}
    fa = q("SELECT COUNT(*) c FROM alerts WHERE created_at>=? AND created_at<?"
           " AND false_alarm=1", start_ts, end_ts)["c"]

    # 确认用时：只统计「既创建又确认」且落在区间内的告警，没确认的不算进平均
    ack = q("SELECT COUNT(*) c, AVG(ack_at-created_at) m FROM alerts"
            " WHERE created_at>=? AND created_at<? AND ack_at IS NOT NULL",
            start_ts, end_ts)
    ack_n, ack_avg = ack["c"], ack["m"]

    dv = {r["status"]: r["c"] for r in conn.execute(
        "SELECT status, COUNT(*) c FROM deliveries WHERE created_at>=? AND created_at<?"
        " GROUP BY status", (start_ts, end_ts))}

    rv = q("SELECT COUNT(*) c, AVG(latency_ms) m FROM verdicts v JOIN events e"
           " ON v.event_id=e.id WHERE e.received_at>=? AND e.received_at<?",
           start_ts, end_ts)
    rv_by = {r["verdict"]: r["c"] for r in conn.execute(
        "SELECT v.verdict, COUNT(*) c FROM verdicts v JOIN events e ON v.event_id=e.id"
        " WHERE e.received_at>=? AND e.received_at<? GROUP BY v.verdict",
        (start_ts, end_ts))}

    top_rule = q("SELECT rule_id, COUNT(*) c FROM alerts WHERE created_at>=? AND created_at<?"
                 " AND rule_id IS NOT NULL GROUP BY rule_id ORDER BY c DESC LIMIT 1",
                 start_ts, end_ts)

    # 最忙的时段（小时），用来告诉家属「几点最容易出事」
    busy = q("SELECT CAST(strftime('%H', received_at/1000, 'unixepoch', 'localtime') AS INTEGER) h,"
             " COUNT(*) c FROM events WHERE received_at>=? AND received_at<?"
             " GROUP BY h ORDER BY c DESC LIMIT 1", start_ts, end_ts)

    return {
        "period": period,
        "start_ts": start_ts,
        "end_ts": end_ts,
        "events": {
            "total": ev_total,
            "by_type": by_type,
            "by_stage": by_stage,
            "tracks": tracks,
            "busiest_hour": busy["h"] if busy else None,
            "busiest_hour_events": busy["c"] if busy else 0,
        },
        "alerts": {
            "total": al_total,
            "by_level": by_level,
            "level2": by_level.get("2", 0),
            "false_alarms": fa,
            "real": al_total - fa,
        },
        "response": {
            "acked": ack_n,
            "ack_rate": round(ack_n / al_total, 3) if al_total else 0.0,
            "avg_ack_s": round((ack_avg or 0) / 1000.0, 1),
        },
        "delivery": {
            # submitted 是「网关受理、拿不到回执」（目前只有微信 ClawBot 是这种）。
            # 对日报的"通知发出几条"来说它和 sent 同属"已经发出去了"，合并计数；
            # 但要区分口径请直接看 deliveries 明细里的 status。
            "sent": dv.get("sent", 0) + dv.get("submitted", 0),
            "failed": dv.get("failed", 0),
            "acked": dv.get("acked", 0),
            "total": sum(dv.values()),
        },
        "review": {
            "count": rv["c"],
            "avg_latency_ms": int(rv["m"]) if rv["m"] else 0,
            "by_verdict": rv_by,
        },
        "top_rule": {"rule_id": top_rule["rule_id"], "count": top_rule["c"]} if top_rule else None,
    }


# --------------------------------------------------------------------------
# 数字校验
# --------------------------------------------------------------------------
def _flatten_numbers(obj, out: set) -> set:
    """把 metrics 里所有数值展平成字符串集合，含整数与一位小数两种写法。

    模型写 0.75 还是 75% 都可能，所以 0.75 要能对上 "0.75" 和 "0.8"（四舍五入），
    比率还可能被写成百分数 75，这些都要放行，不然校验会天天误报。
    """
    if isinstance(obj, bool) or obj is None:
        return out
    if isinstance(obj, (int, float)):
        out.add(str(int(obj)) if float(obj).is_integer() else str(obj))
        out.add("%.1f" % obj)
        # 模型把人话写圆的时候会截断：「45.2 秒」写成「45 秒」是合法表达，不是编数。
        # 只放行截断，不放行进位——44.8 写成 45 才是编的。
        out.add(str(int(obj)))
        if 0 < obj <= 1:
            out.add(str(int(round(obj * 100))))          # 0.75 -> 75（百分数写法）
        return out
    if isinstance(obj, dict):
        for v in obj.values():
            _flatten_numbers(v, out)
        return out
    if isinstance(obj, (list, tuple)):
        for v in obj:
            _flatten_numbers(v, out)
        return out
    if isinstance(obj, str):
        for m in _NUM_RE.findall(obj):
            out.add(m)
            try:
                out.add(str(int(float(m))))
            except ValueError:
                pass
    return out


def verify_summary(summary: str, metrics: dict, allow_text: str = "") -> tuple:
    """摘要里每个数字都要能在 metrics 里找到出处。

    返回 (是否通过, 可疑数字列表)。小整数（0~3）视为量词，放行。

    allow_text 用来放行「摘要本来就该有、但不属于指标」的数字——最典型的是日期
    （2026年11月14日）。不豁免它，每份日报都会被自己的日期判成编数。
    """
    allowed = _flatten_numbers(metrics, set())
    if allow_text:
        _flatten_numbers(allow_text, allowed)
    bad = []
    for tok in _NUM_RE.findall(summary or ""):
        try:
            val = float(tok)
        except ValueError:
            continue
        if val in _QUANTIFIER_OK:
            continue
        if tok in allowed or str(int(val)) in allowed:
            continue
        # 百分比写法：75% 的上限容错
        if tok not in allowed and ("%d" % round(val)) in allowed:
            continue
        bad.append(tok)
    return (len(bad) == 0, bad)


# --------------------------------------------------------------------------
# 摘要
# --------------------------------------------------------------------------
def template_summary(metrics: dict, label: str) -> str:
    """零模型兜底。每个数字都是 metrics 直接填空，不可能对不上。"""
    e, a, r, d, v = (metrics["events"], metrics["alerts"], metrics["response"],
                     metrics["delivery"], metrics["review"])
    parts = []
    if e["total"] == 0:
        parts.append("%s 共记录 0 条事件，家里没有异常。" % label)
    else:
        types = "、".join("%s %d 条" % (type_cn(k), n)
                         for k, n in list(e["by_type"].items())[:3])
        parts.append("%s 共记录 %d 条事件（%s）。" % (label, e["total"], types or "无分类"))
    parts.append("系统产生告警 %d 条，其中二级 %d 条，标记误报 %d 条。" %
                 (a["total"], a["level2"], a["false_alarms"]))
    if a["total"]:
        parts.append("告警确认率 %d%%，平均确认用时 %s 秒。" %
                     (int(round(r["ack_rate"] * 100)), r["avg_ack_s"]))
    parts.append("通知发出 %d 条，失败 %d 条。" % (d["sent"], d["failed"]))
    if v["count"]:
        parts.append("视觉复核 %d 次，平均耗时 %d 毫秒。" % (v["count"], v["avg_latency_ms"]))
    return "".join(parts)


def _slim_metrics(metrics: dict) -> dict:
    """给模型看的精简版指标。

    为什么不全塞：deepseek-flash 是推理模型，**思考过程也占 max_tokens**。
    实测整份 metrics（690 字符、带缩进）会让它思考 1083 token，直接把正文挤成空。
    减掉模型用不上的细节（by_stage / by_verdict / 时间戳），思考量就下来了。
    数字校验仍然对着完整 metrics 做，所以精简不影响把关。
    """
    e, a, r, d, v = (metrics["events"], metrics["alerts"], metrics["response"],
                     metrics["delivery"], metrics["review"])
    return {
        "事件总数": e["total"],
        "事件分类": {type_cn(k): n for k, n in e["by_type"].items()},
        "涉及人数": e["tracks"],
        "最忙时段(小时)": e["busiest_hour"],
        "告警总数": a["total"],
        "二级告警": a["level2"],
        "误报数": a["false_alarms"],
        "告警确认率": r["ack_rate"],
        "平均确认秒": r["avg_ack_s"],
        "通知发出": d["sent"],
        "通知失败": d["failed"],
        "视觉复核次数": v["count"],
        "复核平均毫秒": v["avg_latency_ms"],
    }


def write_summary(metrics: dict, cfg, label: str = "",
                  max_tokens: int = 2000, retries: int = 1) -> tuple:
    """让模型写摘要，写完立刻校验。校验不过重试，还不过就用模板。

    返回 (summary, verify, model)。verify 会写清失败原因，不留没信息量的空括号：
        ok                       通过
        template:empty(finish=length)  正文为空（通常是思考把 token 吃光）
        template:mismatch(99、7) 有数字对不上
        template:exc(APIError)   调不通
    """
    from .review import _client      # 复用同一套客户端配置，避免两处 key

    metrics_text = json.dumps(_slim_metrics(metrics), ensure_ascii=False)
    last = "unknown"
    extra = ""
    for _ in range(retries + 1):
        try:
            resp = _client(cfg).chat.completions.create(
                model=cfg.llm_model,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": USER_TEMPLATE.format(metrics=metrics_text) + extra},
                ],
                max_tokens=max_tokens,
                temperature=0.2,
            )
        except Exception as e:
            return (template_summary(metrics, label or "本期"),
                    "template:exc(%s)" % type(e).__name__, "")

        ch = resp.choices[0]
        text = (ch.message.content or "").strip()

        if not text:
            # 空正文几乎只有一个原因：思考把 token 吃完了。记下证据，翻倍再来。
            last = "empty(finish=%s,tokens=%s)" % (ch.finish_reason, resp.usage.completion_tokens)
            max_tokens *= 2
            continue

        ok, bad = verify_summary(text, metrics, allow_text=label)
        if ok:
            return (text, "ok", cfg.llm_model)

        last = "mismatch(%s)" % "、".join(bad[:5])
        # 把违规数字回灌给模型再试一次，比干等它自己发现问题有效
        extra = "\n注意：上一版里这些数字指标中不存在，禁止出现：%s。" % "、".join(bad[:8])

    return (template_summary(metrics, label or "本期"), "template:" + last, "")


def _label(period: str, start_ts: int) -> str:
    dt = datetime.fromtimestamp(start_ts / 1000.0)
    return dt.strftime("%Y年%m月%d日") if period == "day" else dt.strftime("%Y年%m月")


# --------------------------------------------------------------------------
# 生成
# --------------------------------------------------------------------------
def generate(conn, cfg=None, period: str = "day", day: _date = None,
             use_llm: bool = True, force: bool = False) -> dict:
    """生成一份报表并落库。同名区间已存在时默认复用，不重复烧 token。

    返回 {"id":..., "metrics":..., "summary":..., "verify":..., "reused": bool}
    """
    if cfg is None:
        from . import config
        cfg = config.load()

    start_ts, end_ts, label = day_range(day) if period == "day" else month_range(day)

    if not force:
        old = conn.execute(
            "SELECT * FROM reports WHERE period=? AND start_ts=? AND end_ts=? LIMIT 1",
            (period, start_ts, end_ts)).fetchone()
        if old:
            d = dict(old)
            try:
                d["metrics"] = json.loads(d.get("metrics") or "{}")
            except ValueError:
                d["metrics"] = {}
            d["reused"] = True
            return d

    metrics = compute_metrics(conn, start_ts, end_ts, period)

    if use_llm:
        summary, verify, model = write_summary(metrics, cfg, label=label)
    else:
        summary, verify, model = template_summary(metrics, label), "template:forced", ""

    rid = db_save(conn, period, start_ts, end_ts, label, metrics, summary, verify, model)
    return {
        "id": rid, "period": period, "label": label,
        "start_ts": start_ts, "end_ts": end_ts,
        "metrics": metrics, "summary": summary, "verify": verify, "model": model,
        "reused": False,
    }


def db_save(conn, period, start_ts, end_ts, label, metrics, summary, verify, model) -> int:
    from .db import save_report
    return save_report(conn, period, start_ts, end_ts, label, metrics, summary, verify, model)


# --------------------------------------------------------------------------
# 定时：每天 08:00 生成前一日
# --------------------------------------------------------------------------
def schedule_daily(conn, cfg=None, hour: int = 8) -> "threading.Timer":
    """挂一个每日定点任务。到点生成前一天的日报，失败只打日志不抛。

    用 threading.Timer 一天一挂，不为这个引 APScheduler——
    依赖越少，明天早上演示时炸的概率越低。
    """
    import threading

    def _next_delay() -> float:
        now = datetime.now()
        target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return max(1.0, (target - now).total_seconds())

    def _run():
        try:
            r = generate(conn, cfg, period="day")
            print("[报表] 已生成 %s（verify=%s）" % (r.get("label"), r.get("verify")))
        except Exception as e:
            print("[报表] 生成失败 %s: %s" % (type(e).__name__, e))
        finally:
            schedule_daily(conn, cfg, hour)      # 递归挂下一天

    t = threading.Timer(_next_delay(), _run)
    t.daemon = True
    t.start()
    return t


# --------------------------------------------------------------------------
# 自测 / CLI
# --------------------------------------------------------------------------
def self_test() -> int:
    """自测只测校验逻辑——那是这段代码里唯一"会判错"的地方。

    用假 metrics，不碰数据库、不碰模型，跑得比真报表快一百倍。
    """
    metrics = {
        "events": {"total": 136, "by_type": {"fall": 12, "sit": 80}, "tracks": 3},
        "alerts": {"total": 16, "level2": 5, "false_alarms": 2, "real": 14},
        "response": {"acked": 12, "ack_rate": 0.75, "avg_ack_s": 45.2},
        "delivery": {"sent": 20, "failed": 1},
        "review": {"count": 8, "avg_latency_ms": 2224},
    }
    cases = [
        ("今天记录 136 条事件，告警 16 条，其中二级 5 条。", True, "全用真数"),
        ("今天记录 136 条事件，误报 2 条，确认率 75%。", True, "百分数写法也应通过"),
        ("今天记录 136 条事件，跌倒 99 次。", False, "99 是编的"),
        ("今天一共发生 7 次警报。", False, "7 无出处"),
        ("今天没有异常，记录 0 条。", True, "0 是量词放行"),
        ("今天记录 136 条事件，平均确认 45 秒，复核 2224 毫秒。", True, "小数取整应通过"),
    ]
    print("=" * 66)
    print("日报摘要数字校验自测")
    print("=" * 66)
    passed = 0
    for text, want, why in cases:
        ok, bad = verify_summary(text, metrics)
        mark = "OK " if ok == want else "✗  "
        print("  %s 期望=%-5s 实际=%-5s 可疑=%s  %s"
              % (mark, want, ok, bad or "-", why))
        if ok == want:
            passed += 1

    # 模板输出的每个数字都必须通过自己的校验——这是兜底的兜底
    tpl = template_summary({
        "events": {"total": 136, "by_type": {"fall": 12}},
        "alerts": {"total": 16, "level2": 5, "false_alarms": 2},
        "response": {"ack_rate": 0.75, "avg_ack_s": 45.2},
        "delivery": {"sent": 20, "failed": 1},
        "review": {"count": 8, "avg_latency_ms": 2224},
    }, "2026年11月14日")
    ok_tpl, bad_tpl = verify_summary(tpl, {
        "events": {"total": 136, "by_type": {"fall": 12}},
        "alerts": {"total": 16, "level2": 5, "false_alarms": 2},
        "response": {"ack_rate": 0.75, "avg_ack_s": 45.2},
        "delivery": {"sent": 20, "failed": 1},
        "review": {"count": 8, "avg_latency_ms": 2224},
    }, allow_text="2026年11月14日")
    print("-" * 66)
    print("模板摘要：%s" % tpl)
    print("  模板自校验：%s %s" % ("通过" if ok_tpl else "失败", bad_tpl or ""))
    if ok_tpl:
        passed += 1

    total = len(cases) + 1
    print("-" * 66)
    print("通过 %d / %d" % (passed, total))
    print("自测通过 ✅" if passed == total else "自测失败 ❌")
    return 0 if passed == total else 1


def main() -> int:
    import argparse
    from pathlib import Path

    ap = argparse.ArgumentParser(description="FallCare 日报 / 月报")
    ap.add_argument("--period", choices=["day", "month"], default="day")
    ap.add_argument("--date", help="指定日期 YYYY-MM-DD（默认昨天）")
    ap.add_argument("--no-llm", action="store_true", help="不调模型，只用模板")
    ap.add_argument("--force", action="store_true", help="已存在也重新生成")
    ap.add_argument("--print", dest="do_print", action="store_true", help="打印结果")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        return self_test()

    from . import config, db
    cfg = config.load()
    cfg.ensure_dirs()
    conn = db.open_db(Path(cfg.db_path))

    day = None
    if args.date:
        day = datetime.strptime(args.date, "%Y-%m-%d").date()

    r = generate(conn, cfg, period=args.period, day=day,
                 use_llm=not args.no_llm, force=args.force)
    if args.do_print:
        print(json.dumps({k: v for k, v in r.items() if k != "metrics"},
                         ensure_ascii=False, indent=2))
        print("\n指标：")
        print(json.dumps(r["metrics"], ensure_ascii=False, indent=2))
    else:
        print("报表 #%s %s verify=%s" % (r.get("id"), r.get("label"), r.get("verify")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
