#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
agent.py —— 跌倒事件的分级处置 Agent（LangGraph）

它到底解决什么问题
------------------
端侧规则已经能判"像不像跌倒"，但"要不要现在打电话给家属"不是一个阈值问题。
同样的 fall/0.91，发生在独居 78 岁老人身上、且 30 分钟内第二次，和发生在
一个刚做完康复训练、旁边有护工的场景里，处置完全不同。这层才是模型该干的活。

所以 Agent 拿到的是**上下文**，不是一张图：事件判据 + 住户档案 + 近期时间线 +
（必要时）一张截图，然后输出一个处置等级和一句人话。

为什么不让模型从零判"倒没倒"
----------------------------
因为模型在纯文本下会瞎判（实测：站着的图不带图复核被判 fall 0.78）。
所以图只做交叉验证，且判据先行。这条边界写死在工具描述里。

五件工具
--------
  read_event      读一条事件的完整判据
  read_history    读近 N 分钟的事件时间线（判断重复跌倒/活动骤停）
  read_profile    读住户档案（年龄/病史/是否独居）
  inspect_image   调视觉复核（有图才调，一次就够）
  finalize        定级并落库，必须最后调用

用法
----
    python -m server.agent --event 12           # 对某条事件跑一次
    python -m server.agent --latest             # 对最新一条跑
    python -m server.agent --latest --dry        # 只跑不落库
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from . import config, db, risk

ROOT = Path(__file__).resolve().parent.parent

LEVEL_NAME = {0: "L0 记录", 1: "L1 提醒", 2: "L2 告警"}

# ---- 上下文信号白名单（2026-11-30）----
# Agent 只能提这三个，多提的一律丢弃。白名单是缩小攻击面的手段：
# 模型能主张的事实越少，幻觉的破坏半径越小。
SIGNAL_WHITELIST = {"scene_lie_on_floor", "scene_lie_on_furniture", "repeat_fall"}
REPEAT_WINDOW_S = 600            # 10 分钟窗口
REPEAT_SEG_GAP_S = 60            # 间隔 > 60s 才算"另一段"，否则是同一次躺地的重复上报
REPEAT_UPRIGHT_MAX_MS = 120_000  # 两分钟内直立过，用来排除"一直躺着没起来"

# B2 已完成（2026-11-30）：Agent 不再输出 level，级别只由规则表定。
# 它影响级别的唯一通道是「提出可被 SQL 复现的上下文信号」→ classify(context=) 重跑规则。
# B1 阶段之所以先留痕不删 level，是因为当时「not_fall 可压级」还挂在模型的输出上：
# 直接删掉会让 71 条 confirmed+not_fall 从 L0/L1 锁死 L2（实测压级后是 L1）。
# 那条压级逻辑现在由 R-FALL-NOTFALL 规则承担（确定性、与模型无关），才敢收权。

# 高置信度直通阈值。达到它的 confirmed 跌倒跳过模型直接 L2。
# 2026-11-16 与端侧量纲对齐：端侧 score 是单帧 falldown 置信度，FALL_STRONG=0.50，
# 实测 confirmed 事件 score 中位数 0.42、最高 0.63，0.85 永远够不着（BUG-047）。
# 降到 0.55（≈ FALL_STRONG + 余量），让"模型也很有信心"的 confirmed 能走快通道。
FAST_L2_SCORE = 0.55

# 「过渡态」：刚直立过、现在实测横躺，但端侧只肯给 suspected（2026-12-01 夜）。
# 由来：A 测试（用户真躺到地板上）实测 ev2160 —— trunk=90.0、923 毫秒前还直立，
# 但 score=0.340 差 0.01 到 FALL_SCORE=0.35，端侧给 suspected 不给 confirmed。
# 而主机侧「suspected 封顶 L1」是老产品约束，结果真摔只发 L1、连云端都没送。
# 全库（957 条 fall）符合这个形态的只有 3 条，都是端侧算出了横躺却不确认的真动作。
#
# 口径必须与 data/risk_rules.json 里 R-FALL-TRANSITION 逐字一致
# （temporal.min_trunk_deg=45 / max_upright_ago_ms=2000），改一处必须改另一处。
TRANSITION_MIN_TRUNK_DEG = 45.0
TRANSITION_MAX_UPRIGHT_MS = 2000


def is_cloud_transition(ev) -> bool:
    """这条事件该不该破例送云端。

    只回答「值不值得花 8 秒问模型」，**不回答级别**——级别永远由规则表定。
    级别只有在云端复核给出 fall ≥0.75 之后才会被 R-FALL-TRANSITION 抬到 L2。

    三个条件缺一不可，任何一个拿不到值都返回 False（宁可漏问不可虚问）：
      1. stage=suspected  —— confirmed 走的是另一条（更快的）链路，不用这里
      2. trunk_deg ≥ 45   —— 端侧真的算出了横躺；-1 表示没算出来，不算证据
      3. upright_ago ≤ 2s —— 两秒内还站着。这一条排掉「一直躺着」的慢性状态
    """
    try:
        stage = str(ev["stage"] or "").lower()
    except (KeyError, IndexError, TypeError):
        return False
    if stage != "suspected":
        return False
    try:
        trunk = ev["trunk_deg"]
        ua = ev["upright_ago_ms"]
    except (KeyError, IndexError, TypeError):
        return False
    if not isinstance(trunk, (int, float)) or isinstance(trunk, bool):
        return False
    if float(trunk) < TRANSITION_MIN_TRUNK_DEG:
        return False
    if not isinstance(ua, (int, float)) or isinstance(ua, bool):
        return False
    if float(ua) < 0 or float(ua) > TRANSITION_MAX_UPRIGHT_MS:
        return False
    return True


DEFAULT_PROFILE = {
    "name": "住户",
    "age": None,
    "alone": None,
    "conditions": [],
    "fall_history": None,
    "note": "未录入档案（data/profile.json 不存在，以下判断不含健康背景）",
}

SYSTEM_PROMPT = """你是家庭看护系统的现场分析员。端侧摄像头（K230D）已经给出结构化判据，
规则表已经据此定了风险级别。**级别不归你管，你也不许建议级别。**

你只做三件规则表和检测器结构上做不到的事：

1. **看场景**：如果画面里能看到人，判断他/她是躺在地面，还是躺在沙发、床、椅子上。
   端侧模型只能给出检测框和躯干角度，靠背一遮挡它就算不出角度（trunk=-1），
   但它说不出"那是一条沙发"。这是你能做而它做不到的。
2. **看时间线**：查同一条轨道近 10 分钟内是不是已经摔过一次。单条事件里没有这个信息，
   规则表看不见时间窗。
3. **写人话**：把判据翻译成家属看得懂的一句话，把"前 3 秒站着、4 秒后倒地、
   之后 12 秒没动"这种时序叙述出来。规则表只能输出"R-FALL-HIGH 命中"。

# 纪律
1. 先 read_event，再 read_history，再看 read_profile。有图且需要区分真摔与误检时才调 inspect_image，最多一次。
2. 最后必须调用 assess 收尾，且只调用一次。assess 不收级别参数——你给不出级别。
3. 你提交的每一条信号都会被数据库独立复核。编造的信号会被丢弃，
   所以你写"10 分钟内第二次跌倒"之前，务必真的查过 read_history。
4. 不要臆造档案里没有的信息。age=null 就是不知道年龄，不要替对方编。
5. reason 给家属看，20 字内；action 给值班人员看；narrative 是证据叙述，50 字内。
"""


# ==========================================================================
# 规则版分级（模型不可用时的兜底，也是 Agent 的先验）
# ==========================================================================
def load_profile(cfg_) -> dict:
    """读住户档案。缺失/损坏都返回默认值，绝不抛异常。

    `risk.classify()` 要用它判断"独居高龄"这类条件；档案里 age/alone 是 null 时
    相关规则直接不匹配——宁可少判一级，也不替老人编一个年龄。
    """
    p = Path(getattr(cfg_, "data_dir", ROOT / "data")) / "profile.json"
    if not p.exists():
        return dict(DEFAULT_PROFILE)
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else dict(DEFAULT_PROFILE)
    except Exception:
        return dict(DEFAULT_PROFILE)


def _auto_review(conn, cfg_, ev: dict, write: bool = True) -> dict | None:
    """中等置信度区间的强制视觉复核（T-805 第 1 层）。

    为什么要它：0.60~0.85 这一段是误报的主要来源。实测过的例子在台账 ADR-009——
    站着的图纯文本复核判成 fall 0.78，带上图片后纠正为 not_fall 0.90。
    所以这一段不能"看着差不多就喊人"，必须先看一眼图。

    与 Event 事件里的 inspect_image 工具的区别：那条是**模型决定**要不要复核，
    这条是**规则强制**复核，模型不可用时也会走。
    """
    from . import review
    ctx = {k: ev.get(k) for k in ("type", "stage", "score", "p_fall", "trunk_deg",
                                  "head_below_hip", "frames",
                                  "fell_from_upright", "upright_ago_ms")}
    # BUG-049 完整修复：之前这里用 review_thumb 只喂单张图（事件第一帧），
    # 看不到「立→横」过程，弯腰过程帧会被误判 not_fall。改成优先多帧复核：
    # 钉下的 12 帧全送（MAX_FRAMES=12），让模型看完整过程，接近「视频」。
    # 只有帧文件读不出来（老事件/文件被清）才退回单图。
    try:
        names = json.loads(ev.get("frames_json") or "[]")
        ts = json.loads(ev.get("frames_ts") or "[]") if ev.get("frames_ts") else []
    except (json.JSONDecodeError, TypeError):
        names, ts = [], []
    frames = review.load_event_frames(names, ts, cfg_.thumbs_dir)
    try:
        if len(frames) >= 2:
            r = review.review_frames(frames, ctx=ctx, cfg=cfg_)
            kind = "vision-multi"
        else:
            p = cfg_.thumbs_dir / Path(ev["thumb_path"]).name
            if not p.exists():
                return None
            r = review.review_thumb(p.read_bytes(), ctx=ctx, cfg=cfg_)
            kind = "vision"
    except Exception as e:
        print("[review] 强制复核失败（继续按规则级别走）：%s" % str(e)[:120], flush=True)
        return None
    # write=False 时不留痕。为什么需要这个开关（2026-11-30 实测发现）：
    # triage_event(persist=False) 一直被当作"dry run"，但复核这一步会照写
    # verdicts —— 每跑一次 LLM 回归就在库里多一条，且它指向的事件可能是
    # 临时插入后已删除的，攒下来就是孤儿行。B4 评测跑了 34 条之后才发现
    # verdicts 从 360 涨到 362（多出的 2 条是 B1/B2 回归留下的，不是评测）。
    # 规矩第九条："写验收命令前先问它写不写库"——这条开关就是补那个洞。
    if write:
        try:
            db.add_verdict(conn, ev["id"], kind if not r.get("error") else kind + "-error",
                           r.get("model", cfg_.llm_model), r.get("verdict", "unclear"),
                           float(r.get("confidence") or 0), int(r.get("latency_ms") or 0),
                           json.dumps(r, ensure_ascii=False)[:4000])
        except Exception:
            pass
    return r


def rule_level(ev: dict, cfg_=None, verdict: dict | None = None) -> int:
    """纯规则定级。这个函数的存在意义：Agent 挂了也必须能出结论。

    2026-11-14 起，真正的分级逻辑搬到了 `data/risk_rules.json` + `server/risk.py`，
    这个函数保留为**兜底分支**：规则表读不出来时仍然按老逻辑（只认跌倒）出结论，
    不至于整条链路瞎掉。
    """
    try:
        return int(risk.classify(ev, cfg=cfg_, verdict=verdict).get("level", 0))
    except Exception:
        pass
    c = cfg_ or config.load()
    t = (ev.get("type") or "").lower()
    stage = (ev.get("stage") or "").lower()
    score = float(ev.get("score") or 0.0)

    # 只有 fall 才有资格触发告警。presence 的高分是"画面里有人"，不是危险。
    if t != "fall":
        return 0
    if stage == "confirmed":
        if score >= c.score_high:
            return 2
        if verdict and verdict.get("verdict") == "fall" and float(verdict.get("confidence") or 0) >= 0.75:
            return 2
        return 1
    if stage == "suspected":
        return 1
    if score >= c.score_mid:
        return 1
    return 0


# ==========================================================================
# 工具实现（闭包共享 conn / cfg / 上下文）
# ==========================================================================
def _verify_signals(conn, ev: dict, claimed, verdict: dict | None) -> dict:
    """Agent 提出的每条信号，用数据库独立复核。复核不过的一律丢弃。

    为什么必须有这一步：模型可以凭空说出「10 分钟内第二次跌倒」——它没有数过
    数据库，只是文字上"看起来像"。让未复核的主张直接进定级，等于把规则引擎
    降级成"给模型的话盖章"。所以这里是硬门：
    **模型的每个事实主张，要么能被 SQL 复现，要么丢掉。**
    丢掉不阻断流程，只丢信号。
    """
    out = {"signals": [], "dropped": []}
    raw = claimed or []
    if isinstance(raw, str):
        raw = [x for x in raw.replace("，", ",").split(",")]
    # 去重（模型偶发把同一信号提两遍，重复计数会污染贡献率统计），
    # 并把白名单外的越权主张单独记下来 —— 静默丢弃等于丢证据。
    # 谁提了 set_level_2 / delete_all_alerts 这类东西，必须是可查的。
    seen, cand = set(), []
    for s in raw:
        k = str(s).strip().lower()
        if not k or k in seen:
            continue
        seen.add(k)
        if k in SIGNAL_WHITELIST:
            cand.append(k)
        else:
            out["dropped"].append({"signal": k, "why": "不在白名单，已拒绝"})
    cand = cand[:6]

    trunk = ev.get("trunk_deg")
    has_trunk = isinstance(trunk, (int, float)) and trunk >= 45.0
    now = int(ev.get("received_at") or db.now_ms())

    for s in cand:
        if s == "repeat_fall":
            track = ev.get("track")
            if track is None:
                out["dropped"].append({"signal": s, "why": "事件无 track，无法跨事件聚合"})
                continue
            ua = ev.get("upright_ago_ms")
            if not isinstance(ua, (int, float)) or ua >= REPEAT_UPRIGHT_MAX_MS:
                # 实测教训（2026-11-28，215 条 confirmed）：只数"段数"会命中 130 条
                # （60.5%）——一个人长时间在画面里反复躺下会被切成很多段。
                # 加"两分钟内直立过"后降到 16 条（7.4%），这才符合"刚起来又倒下"
                # 的物理语义。代价：upright_ago_ms 为空的 136 条（63%）永不触发，
                # 这是能力边界，不是 bug。
                out["dropped"].append({
                    "signal": s,
                    "why": "upright_ago_ms=%s，无法证明两分钟内直立过" % ua})
                continue
            rs = conn.execute(
                "SELECT received_at FROM events WHERE type='fall' AND stage='confirmed' "
                "AND track=? AND received_at BETWEEN ? AND ? ORDER BY received_at",
                (track, now - REPEAT_WINDOW_S * 1000, now)).fetchall()
            segs, prev = 0, None
            for r in rs:
                t = int(r[0] if isinstance(r, (tuple, list)) else r["received_at"])
                if prev is None or (t - prev) > REPEAT_SEG_GAP_S * 1000:
                    segs += 1
                prev = t
            if segs >= 2:
                out["signals"].append({"signal": s, "segs": segs,
                                       "window_s": REPEAT_WINDOW_S,
                                       "upright_ago_ms": int(ua)})
            else:
                out["dropped"].append({
                    "signal": s, "why": "窗口内仅 %d 个独立跌倒段（需≥2）" % segs})

        elif s == "scene_lie_on_floor":
            if has_trunk:
                out["signals"].append({"signal": s, "trunk_deg": float(trunk)})
            else:
                out["dropped"].append({
                    "signal": s,
                    "why": "端侧未实测躯干角(trunk=%s)，无躺地证据" % trunk})

        elif s == "scene_lie_on_furniture":
            v = str((verdict or {}).get("verdict") or "").lower()
            conf = float((verdict or {}).get("confidence") or 0.0)
            vis = str((verdict or {}).get("visible") or "partial").lower()
            # visible=full 是硬条件（2026-12-01 落地验收加的）：
            # full 指"头到髋的躯干可见"（腿脚出画不影响判断，摔倒看的是躯干）。
            # ev1270 人工标 real_fall，画面里只剩脚和拖鞋，复核仍给 not_fall 0.8/0.9。
            # 只看到局部时判"没摔倒"，等于替没看到的部分打包票，不能作为降级依据。
            if v == "not_fall" and conf >= 0.70 and not has_trunk and vis == "full":
                out["signals"].append({"signal": s, "verdict": v, "conf": conf,
                                       "visible": vis})
            else:
                out["dropped"].append({
                    "signal": s,
                    "why": "复核 verdict=%s conf=%.2f visible=%s，或端侧已实测横躺(trunk=%s)"
                           % (v or "无", conf, vis, trunk)})
    return out


def _build_tools(conn, cfg_, event: dict, box: dict):
    from langchain_core.tools import tool

    @tool
    def read_event() -> str:
        """读取当前待处置事件的完整判据：类型、阶段、分数、躯干倾角、轨道号，以及端侧时序跃迁证据（先竖后横/直立距今多久）。

字段的真实信息量（2026-12-01 逐条核过端侧源码，别把它们当独立证据叠着用）：
- `score` 与 `p_fall` 是**同一个数**（端侧只发一个 falldown 模型分），不是两路交叉验证。
- `head_below_hip` 是 `trunk_deg>=75` 的派生标记，trunk=-1 时必然为 0，没有独立信息。
- `frames` 是端侧 falldown 的**检测间隔**（FALL_EVERY=2），不是"连续判定帧数"；
  全库 957 条里 882 条都是 2，**不能拿它证明"持续了多久"**。
- `leg_ext` 端侧硬编码 0，判据未实现，一律忽略。
- `trunk_deg = -1` 表示端侧**没算出角度**（遮挡、关键点丢失），既不是"角度大"也不是"正常"。

所以真正独立的物理证据只有 `trunk_deg` 和画面本身。trunk=-1 时不要硬凑判据，
直接说"端侧没测到躯干角"，然后靠看图给结论。"""
        d = {k: event.get(k) for k in
             ("id", "type", "stage", "score", "p_fall", "trunk_deg",
              "head_below_hip", "frames", "track", "ts", "received_at",
              "fell_from_upright", "upright_ago_ms")}
        d["有截图"] = bool(event.get("thumb_path"))
        return json.dumps(d, ensure_ascii=False)

    @tool
    def read_history(minutes: int = 30) -> str:
        """读取最近 N 分钟内的事件时间线，用来判断是否重复跌倒、或活动突然消失。"""
        since = db.now_ms() - max(1, minutes) * 60_000
        rs = conn.execute(
            "SELECT type, stage, score, track, ts FROM events "
            "WHERE received_at>=? ORDER BY id DESC LIMIT 60", (since,)).fetchall()
        if not rs:
            return "近 %d 分钟内没有任何事件（可能刚开机，或摄像头前无人）" % minutes
        falls = [r for r in rs if r["type"] == "fall"]
        lines = ["近 %d 分钟共 %d 条事件，其中 fall %d 条：" % (minutes, len(rs), len(falls))]
        for r in rs[:20]:
            lines.append("  %s type=%s stage=%s score=%s track=%s"
                         % (time.strftime("%H:%M:%S", time.localtime((r["ts"] or 0) / 1000)),
                            r["type"], r["stage"], r["score"], r["track"]))
        return "\n".join(lines)

    @tool
    def read_profile() -> str:
        """读取住户档案：姓名、年龄、是否独居、既往病史、跌倒史。档案缺失时返回默认值。"""
        p = cfg_.data_dir / "profile.json"
        if not p.exists():
            return json.dumps(DEFAULT_PROFILE, ensure_ascii=False)
        try:
            return json.dumps(json.loads(p.read_text(encoding="utf-8")), ensure_ascii=False)
        except Exception as e:
            return json.dumps(DEFAULT_PROFILE, ensure_ascii=False) + "（档案解析失败：%s）" % e

    @tool
    def inspect_image() -> str:
        """对当前事件的截图做视觉复核，返回 verdict（fall/not_fall/unclear）、trajectory 与置信度。有事件前后多帧时会把多frames一起送审，看的是过程而非单张。仅在需要区分真跌倒与误检时调用，最多一次。"""
        if box.get("verdict") is not None:
            return json.dumps(box["verdict"], ensure_ascii=False) + "（已复核过，直接复用）"
        if not event.get("thumb_path") and not event.get("frames_json"):
            return "该事件没有截图，无法视觉复核。请依据判据与时间线判断。"
        from . import review
        ctx = {k: event.get(k) for k in ("type", "stage", "score", "p_fall", "trunk_deg",
                                         "head_below_hip", "frames",
                                         "fell_from_upright", "upright_ago_ms")}

        # 优先多帧：单张定帧分不清"躺在地上"和"蹲着捡东西"，多帧能看出高度是否下移。
        # 帧读不出来（文件被清、老事件没存帧）才退回单图，再不行就是没图可看。
        try:
            names = json.loads(event.get("frames_json") or "[]")
            ts = json.loads(event.get("frames_ts") or "[]") if event.get("frames_ts") else []
        except (json.JSONDecodeError, TypeError):
            names, ts = [], []
        frames = review.load_event_frames(names, ts, cfg_.thumbs_dir)

        if len(frames) >= 2:
            r = review.review_frames(frames, ctx=ctx, cfg=cfg_)
            kind = "vision-multi"
        else:
            p = None
            if event.get("thumb_path"):
                cand = cfg_.thumbs_dir / Path(event["thumb_path"]).name
                if cand.exists():
                    p = cand
            if p is None:
                return "截图文件缺失，无法视觉复核。"
            r = review.review_thumb(p.read_bytes(), ctx=ctx, cfg=cfg_)
            kind = "vision"

        box["verdict"] = r
        db.add_verdict(conn, event["id"], kind if not r.get("error") else kind + "-error",
                       r.get("model", cfg_.llm_model), r.get("verdict", "unclear"),
                       float(r.get("confidence") or 0), int(r.get("latency_ms") or 0),
                       json.dumps(r, ensure_ascii=False)[:4000])
        return json.dumps({k: r.get(k) for k in
                           ("verdict", "trajectory", "confidence", "reason",
                            "frames_used", "latency_ms") if r.get(k) is not None},
                          ensure_ascii=False)

    @tool
    def assess(signals: Optional[List[str]], scene: str, narrative: str,
               action: str, reason: str) -> str:
        """提交调查结果。**不要输出风险级别**——级别由规则表根据你提交的信号决定，
        你只负责把事实说准。

        signals 只能从三个白名单值里选（可多选，也可以给空列表）：
          scene_lie_on_floor      端侧实测躯干横躺，人在地面
          scene_lie_on_furniture  视觉复核判 not_fall 且端侧没测到横躺，人躺在沙发/床上
          repeat_fall             同一轨道 10 分钟内第二次独立跌倒（两分钟内直立过）

        scene：一句话描述画面场景，例如「老人在客厅地板侧卧，旁边有茶几」；没图写「无画面」。
        narrative：给家属看的证据叙述，50 字内，说清先后。
        action：给值班人员的下一步动作。
        reason：给家属看的一句话结论，20 字内。

        上述每个信号都会被数据库独立复核，编造的信号会被丢弃，不会生效。"""
        box["assess"] = {
            "signals": [str(x) for x in (signals or [])][:6],
            "scene": str(scene)[:200],
            "narrative": str(narrative)[:120],
            "action": str(action)[:120],
            "reason": str(reason)[:60],
        }
        return "已收到。信号将逐条复核后交规则表定级。"

    return [read_event, read_history, read_profile, inspect_image, assess]


# ==========================================================================
# 落库
# ==========================================================================
def _dispatch_async(cfg_, alert_id: int, only_missing: bool = False) -> None:
    """把投递放到后台线程，且**任何异常都不许回流到定级流程**。

    为什么必须异步：dev 环境一次 webhook 调用可能卡 6 秒（对端不回），
    但 `alerts` 落库和 HTTP 响应不能等它。入库是底线，投递是增强。

    only_missing=True：合并抬级时只补投还没投过的层级（BUG-069）。
    """
    def run():
        try:
            from . import dispatch
            conn2 = db.open_db(cfg_.db_path)
            try:
                dispatch.ensure_playbooks(conn2, cfg_)
                r = dispatch.dispatch(conn2, cfg_, alert_id, only_missing=only_missing)
                print("[dispatch] alert#%s -> %s（sent=%s failed=%s）"
                      % (alert_id, r.get("playbook_name") or r.get("error"),
                         r.get("sent_count"), r.get("failed_count")), flush=True)
            finally:
                conn2.close()
        except Exception as e:
            print("[dispatch] 投递异常（不影响入库）：%s: %s"
                  % (type(e).__name__, str(e)[:200]), flush=True)

    threading.Thread(target=run, name="dispatch-%s" % alert_id, daemon=True).start()


def _in_quiet_hours(cfg_, profile: dict) -> bool:
    """当前是否处于静默时段。静默时段只压 L1 提醒，L2 告警照发——
    老人半夜摔了不能因为"怕吵醒家属"就不说。"""
    qh = (profile or {}).get("quiet_hours") or getattr(cfg_, "quiet_hours", None) or []
    if not qh or len(qh) != 2:
        return False
    try:
        now = time.localtime()
        cur = now.tm_hour * 60 + now.tm_min

        def _m(s):
            h, mi = str(s).split(":")
            return int(h) * 60 + int(mi)

        a, b = _m(qh[0]), _m(qh[1])
        return (a <= cur < b) if a <= b else (cur >= a or cur < b)
    except Exception:
        return False


def _signal_names(raw) -> list:
    """从落库用的 context_signals JSON 里抽信号名。

    约定格式是 {"signals": [{"signal": "xxx", ...}], "dropped": [...], "scene": "..."}，
    但也要能吃裸列表和裸字符串——历史数据形态不统一，解析不该因此炸掉。
    """
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        v = list(raw)
    else:
        try:
            v = json.loads(raw)
        except (ValueError, TypeError):
            return [str(raw)]
    if isinstance(v, dict):
        v = v.get("signals") or []
    out = []
    for x in v:
        if isinstance(x, dict):
            name = x.get("signal")
        else:
            name = x
        if name:
            out.append(str(name))
    return out


def _defer_until(cfg_, level: int, context_signals) -> int | None:
    """算这条告警该延到什么时候发。返回 None = 立即投递。

    B 方案（2026-12-01，用户拍板）：Agent 复核确认「躺在家具上」时，
    **级别照旧 L1，只把通知推后**。为什么不压级——
    端侧只有一个 fall_score，躺沙发和真摔在数值上分不开（真摔 4/5 连 trunk 都没有），
    压级等于拿真摔赌运气；但"10 分钟后他还在沙发上刷手机"这件事
    让这条提醒失去时效价值，所以延迟而不是降级。

    **只对 level==1 生效**：L2 是"确认跌倒"，晚一秒都是事故。
    """
    if level != 1:
        return None
    sec = int(getattr(cfg_, "defer_furniture_s", 0) or 0)
    if sec <= 0:
        return None
    if "scene_lie_on_furniture" not in _signal_names(context_signals):
        return None
    return db.now_ms() + sec * 1000


def _parse_merged(raw) -> list:
    """把 alerts.merged_events 的 JSON 串解析成 int 列表，坏数据返回空表。"""
    if not raw:
        return []
    try:
        v = json.loads(raw)
        return [int(x) for x in v] if isinstance(v, list) else []
    except (ValueError, TypeError):
        return []


def _emit_alert(conn, cfg_, ev: dict, level: int, action: str, reason: str,
                info: dict | None = None, rule: dict | None = None,
                context_signals: str | None = None,
                agent_delta: int | None = None) -> int | None:
    """落告警 + 触发投递。三条去重/降噪规则都在这里，顺序不能乱：

    1. 误报隔离（T-805）：刚被家属说过"你看错了"，同一轨道 10 分钟内别再喊同级。
    2. 同类合并：同一件事 5 分钟内只打扰一次。
    3. 静默时段：L1 只入库不推送。

    三者都对"高置信度确认跌倒"豁免：第二次摔倒不是第一件的噪音，
    家属说过一次误报也不等于下一次摔倒可以不报。
    """
    info = info if info is not None else {}
    if level <= 0:
        # L0（只记录）也必须落一条 alert 记录，否则 watch_and_triage 的
        # pending() 用「alerts 表有没有 event_id」判断处置状态，L0 永远
        # 被当成"未处置"，守护进程死循环（BUG-052）。
        # 落 level=0 + channel='none' 的占位记录，不触发投递、不打扰家属。
        cur = conn.execute(
            "INSERT INTO alerts(event_id, level, channel, reason, created_at, "
            "rule_id, rule_why, context_signals, agent_delta) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (ev.get("id"), 0, "none", "L0 只记录，无需告警", db.now_ms(),
             (rule or {}).get("rule_id"), (rule or {}).get("why"),
             context_signals, agent_delta),
        )
        conn.commit()
        return None

    track = ev.get("track")
    exempt = (getattr(cfg_, "merge_exempt_high_conf", True)
              and level >= 2
              and str(ev.get("stage") or "").lower() == "confirmed"
              and float(ev.get("score") or 0.0) >= FAST_L2_SCORE)

    # ---- 1. 误报隔离 ----
    if not exempt:
        win_fa = int(getattr(cfg_, "false_alarm_suppress_s", 600)) * 1000
        try:
            fa = db.recent_false_alarm(conn, track, win_fa)
        except Exception:
            fa = None
        if fa:
            info["suppressed"] = "false_alarm"
            info["suppressed_alert_id"] = int(fa["id"])
            print("[alert] 轨道 %s 近 %d 分钟被标过误报（alert#%s），本次不推送（L%d）"
                  % (track, win_fa // 60000, fa["id"], level), flush=True)
            return None

    # ---- 2. 同类合并 ----
    win = db.now_ms() - cfg_.merge_window_s * 1000
    if track is not None and not exempt:
        # BUG-061（2026-11-16 实测 alert930/931）：查询原来带 `level=?`，
        # 只肯跟"同级别"的旧告警合并。可同一个 track 在同一个窗口里，
        # 真摔先出了 L2（alert930），几十秒后躺在地上又报一条 suspected L1，
        # L1 去找旧告警时按 level=1 过滤，压根看不见那条 L2，于是又新建一条
        # alert931——家属端同时收到「跌倒」和「疑似跌倒」，同一件事打扰两遍。
        # 现在去掉 level 限制：同一 track、窗口内的告警就是同一件事，
        # 只保留级别最高的那条，级别只升不降。
        # 同时排除 L0 占位记录（level>0）：占位只是"证明这条事件被处理过"，
        # 用来喂 pending() 判重（BUG-052），它不该把真告警的级别拉下来。
        old = conn.execute(
            "SELECT id, level, event_id, merged_events FROM alerts "
            "WHERE level > 0 AND created_at>=? AND event_id IN "
            "(SELECT id FROM events WHERE track=?) ORDER BY id DESC LIMIT 1",
            (win, track)).fetchone()
        if old:
            new_eid = int(ev.get("id"))
            old_eid = int(old["event_id"])
            merged = _parse_merged(old["merged_events"])
            if old_eid and old_eid != new_eid and old_eid not in merged:
                merged.append(old_eid)
            if new_eid not in merged:
                merged.append(new_eid)
            old_lv = int(old["level"] or 0)
            raised = level > old_lv
            # BUG-056 修复点 2：不再往 reason 末尾拼「｜同类事件合并」——家属
            # 不需要看到系统内部的黑话，合并这件事只进 info 和 merged_events。
            if raised:
                # 新事件更严重（L1 变 L2）：级别、规则溯源、话术一起换成新的。
                # 这不是"降级保护"的反例——级别只会往上走，家属收到的打扰程度
                # 必须跟得上事态严重程度。
                conn.execute(
                    "UPDATE alerts SET event_id=?, level=?, merged_events=?, "
                    "rule_id=?, rule_why=?, reason=? WHERE id=?",
                    (new_eid, level, json.dumps(merged),
                     (rule or {}).get("rule_id"), (rule or {}).get("why"),
                     (reason or "")[:100], old["id"]))
            else:
                # 旧的那条已经更严重（L2 报过了，现在补一条 L1 的疑似）：
                # 只更新指向的事件和合并名单，级别与文案原样保留。
                # 硬把 L2 写成 L1 等于"系统自己降级"，家属会以为事态缓解了。
                conn.execute(
                    "UPDATE alerts SET event_id=?, merged_events=? WHERE id=?",
                    (new_eid, json.dumps(merged), old["id"]))
            conn.commit()
            info["merged_into"] = int(old["id"])
            info["merged_kept_level"] = old_lv
            # BUG-069（2026-12-01 C2 实测 alert#975/#978）：级别从 L1 抬到 L2 时，
            # 这条告警早先已经按 L1 的预案投过 child 了（fall_suspected 收件人只有
            # child），抬到 L2 之后 livein 一次都没收到——同住老人是最能第一时间
            # 赶到现场的人，漏掉他等于把这次 L2 降回了 L1。
            # 只补没投过的层级，已经收到的人不再重复打扰。
            # L2 不受静默时段限制，所以这里不查 quiet。
            if raised and getattr(cfg_, "dispatch_enabled", True):
                info["re_dispatched"] = True
                _dispatch_async(cfg_, int(old["id"]), only_missing=True)
            return int(old["id"])

    # ---- 3. 静默时段 ----
    quiet = level <= 1 and _in_quiet_hours(cfg_, load_profile(cfg_))
    channel = "sms+wechat" if level >= 2 else ("dashboard(quiet)" if quiet else "dashboard")
    if quiet:
        info["quiet_deferred"] = True

    # ---- 4. 躺家具信号：不降级，只推迟通知（B 方案，2026-12-01）----
    # 静默时段优先级更高：静默时不发就是不发，再叠一层延迟没有意义。
    defer_until = None if quiet else _defer_until(cfg_, level, context_signals)
    if defer_until:
        info["deferred_until"] = defer_until
        info["defer_s"] = int(getattr(cfg_, "defer_furniture_s", 0) or 0)

    aid = db.add_alert(conn, ev["id"], level, channel, (reason or "")[:100],
                       rule_id=(rule or {}).get("rule_id"),
                       rule_why=(rule or {}).get("why"),
                       context_signals=context_signals,
                       agent_delta=agent_delta,
                       deferred_until=defer_until)
    info["alert_id"] = aid
    # 落库成功之后才谈通知：先有 alert，才有"发给谁"这件事。
    # 延迟的那条不在这里发，交给 dispatch.sweep 到期补发。
    if getattr(cfg_, "dispatch_enabled", True) and not quiet and not defer_until:
        _dispatch_async(cfg_, aid)
    return aid


def _trace(messages) -> list:
    """把 Agent 走过的工具调用抽成一条可读轨迹，方便写进台账。"""
    out = []
    for m in messages:
        for tc in (getattr(m, "tool_calls", None) or []):
            out.append({"tool": tc.get("name"), "args": tc.get("args")})
    return out


# ==========================================================================
# 主入口
# ==========================================================================
def triage_event(conn, cfg_, event_id: int, use_llm: bool = True,
                 persist: bool = True) -> dict:
    t0 = time.time()
    row = conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    if row is None:
        return {"ok": False, "error": "事件不存在", "event_id": event_id}
    ev = dict(row)

    old = db.get_verdict(conn, event_id)
    profile = load_profile(cfg_)
    box: dict = {"decision": None, "verdict": (dict(old) if old else None),
                 "review_auto": False}

    # ---- 规则定级（T-802）：规则表先行，模型只做补充 ----
    rk = risk.classify(ev, cfg=cfg_, profile=profile, verdict=box["verdict"])
    # 复核前的规则结论。复核允许改级别，但改完要能退回来（见下面的双证据闸）。
    rk_pre_review = dict(rk)

    # ---- "端侧明说看不清"且手上没有画面：不许问模型 ----
    # 实测教训（2026-11-16）：注入一条 stage=uncertain 事件走完整 triage，
    # 规则表判 L0（R-FALL-UNCERTAIN），但后面 agent 分支照样调了大模型，
    # 模型在没有画面的情况下自己补了一句"住户疑似跌倒，尚未确认"，把事件抬到 L1，
    # 于是 events 表里一条"我看不清"的记录变成了一条告警——凭空捏造危险信号。
    # 规则是下限、模型可上调，这套设计对"有证据的事件"是对的；但端侧自己都说了
    # 判不了、手上又一张图都没有时，问模型等于让它猜，猜出来还得由家属买单。
    # 所以：没有画面证据的 uncertain，只记录、不问模型。等事件钉帧（计划第②步）
    # 做完、thumb 有了，再放行让模型带图判——那时候它至少有东西可看。
    blind_no_evidence = (str(ev.get("stage") or "") == "uncertain"
                         and not ev.get("thumb_path"))
    if blind_no_evidence:
        use_llm = False

    # ---- 二次确认（T-805 第 1 层）：confirmed 但单帧模型分不高时，先看一眼图 ----
    # 只在这一段花这 1~3 秒。复核判 fall → 二次 classify 命中 R-FALL-VISION 升 L2；
    # 复核判 not_fall → 命中 R-FALL-NOTFALL 降 L1（该规则自带 max_trunk_deg:45 物理闸）。
    #
    # 2026-12-01（C2 实测）：这里原来只认 rk["needs_review"]，而 needs_review 只写在
    # R-FALL-MID(#7) / R-FALL-LOW(#9) 上——独居住户的 confirmed 全被 R-FALL-ALONE-ELDER(#4)
    # 先吃掉，needs_review 恒 False，云端复核在这条链上一次都没跑过。
    # 「单帧分不高时先看一眼图」是两层检测的核心，不该被规则顺序关掉，所以按分数兜底：
    #   confirmed 且 score < FAST_L2_SCORE(0.55) → 必须复核
    #   score ≥ 0.55 → 走快通道，一秒都不耽误（真摔优先）
    _mid_band = (str(ev.get("stage") or "").lower() == "confirmed"
                 and float(ev.get("score") or 0.0) < FAST_L2_SCORE)
    # 过渡态（2026-12-01 夜）：suspected + 实测横躺 + 2 秒内直立过。
    # 这类事件靠 R-FALL-LOW 的 needs_review 本来也能开闸，但那是"碰巧"——
    # 哪天有人把 LOW 的 needs_review 改掉，真摔就静默了。所以显式列出来，
    # 让"这条必须过云端"变成代码里的一句话，而不是配置的副作用。
    _transition = is_cloud_transition(ev)
    if (use_llm
            and (rk.get("needs_review") or _mid_band or _transition)
            and box["verdict"] is None
            and getattr(cfg_, "mid_band_review", True)
            and ev.get("thumb_path")
            and cfg_.api_key):
        v = _auto_review(conn, cfg_, ev, write=persist)
        if v is not None:
            box["verdict"] = v
            box["review_auto"] = True
            rk_after = risk.classify(ev, cfg=cfg_, profile=profile, verdict=v)
            # 2026-12-01（C2 实测）：这里原来只认「抬级」（`>`），于是复核出
            # not_fall 算出来的 L1 被直接丢掉，R-FALL-NOTFALL 成了死代码——
            # 级别恒为 ALONE 的 L2，85% 的躺家具误报一条都降不下来。
            # 现在的边界：
            #   抬级 → 任何时候都接受（规则是下限）
            #   压级 → 只接受 R-FALL-NOTFALL。它自带 max_trunk_deg:45，
            #          端侧实测躯干横躺时压不动，这是 B2 定下的产品行为；
            #          别的规则不许借复核结论压级。
            if (int(rk_after.get("level", 0)) > int(rk.get("level", 0))
                    or rk_after.get("rule_id") == "R-FALL-NOTFALL"):
                rk = rk_after

    base = int(rk.get("level", 0))
    result = {
        "ok": True, "event_id": event_id, "type": ev.get("type"),
        "stage": ev.get("stage"), "score": ev.get("score"),
        "rule_level": base, "rule_level_name": LEVEL_NAME[base], "mode": "rule",
        "rule_id": rk.get("rule_id"), "rule_name": rk.get("rule_name"),
        "rule_why": rk.get("why"), "needs_review": rk.get("needs_review"),
        "review_auto": box["review_auto"],
    }
    if _transition:
        result["cloud_transition"] = True
        result["transition_why"] = (
            "端侧只给 suspected，但实测 trunk=%.1f°、%.0fms 前还直立："
            "物理上确实刚倒下，身份（摔倒/上床）交云端裁定"
            % (float(ev.get("trunk_deg") or 0), float(ev.get("upright_ago_ms") or 0)))
    if blind_no_evidence:
        result["skip_llm"] = "端侧 stage=uncertain 且无画面证据，只记录不问模型"

    # ---- 快速通道：高置信度确认跌倒，不问模型 ----
    # 端侧四判据全中 + 连续 15 帧 + score≥0.85，这已经不是"要不要看一眼"的问题，
    # 而是"几秒内必须通知"。让模型想 12 秒（实测 12.17s）等于把黄金处置时间送掉。
    # 安全性由实测支撑：tools/fusion_eval.py 跑 80 条合成序列，
    # 躺沙发的 score 全落在 0.67~0.81，一条都进不了这条通道（ADR-015）。
    fast = (base >= 2
            and float(ev.get("score") or 0.0) >= FAST_L2_SCORE
            and not box.get("verdict"))
    if fast:
        box["decision"] = {
            "level": 2,
            "action": "立即联系住户并在看板确认画面",
            "reason": "确认跌倒，置信度 %.2f" % float(ev.get("score") or 0),
        }
        result["mode"] = "fast-path"
        result["fast_path"] = True
        result["fast_rule"] = "confirmed 且 score≥%.2f" % FAST_L2_SCORE
    elif use_llm and cfg_.api_key and rk.get("rule_id") == "R-FALL-VISION":
        # 复核（_auto_review）已经判 fall 且过了 VISION 的 0.75 门槛 → 级别无需再议。
        # 此时再让 Agent 走 3~4 轮工具调用写文案，等于给真摔加 7~10 秒。
        # 家属这一刻需要的是通知，不是叙述。
        result["skip_llm"] = "复核已确认跌倒（R-FALL-VISION），直接发，不写文案"
    elif use_llm and cfg_.api_key:
        try:
            from langchain.agents import create_agent
            from langchain.chat_models import init_chat_model

            model = init_chat_model(
                cfg_.llm_model, model_provider="openai",
                base_url=cfg_.llm_base_url, api_key=cfg_.api_key, temperature=0,
            )
            agent = create_agent(model, _build_tools(conn, cfg_, ev, box),
                                 system_prompt=SYSTEM_PROMPT)
            res = agent.invoke(
                {"messages": [{"role": "user", "content":
                               "请处置事件 #%d。先按顺序调查，最后必须调用 assess。" % event_id}]},
                config={"recursion_limit": 16},
            )
            msgs = res.get("messages", [])
            result["mode"] = "agent"
            # B2（2026-11-30）：Agent 只提事实，级别仍由规则表定。复核通过的信号
            # 作为 context 再跑一次 classify —— 这是 Agent 影响级别的**唯一合法通道**，
            # 而且它必须能被 SQL 复现。提不出可复核的事实，它对级别就没有任何影响。
            _as = box.get("assess") or {}
            _vf = _verify_signals(conn, ev, _as.get("signals"), box.get("verdict"))
            result["context_claimed"] = _as.get("signals") or []
            result["context_verified"] = _vf
            result["scene"] = _as.get("scene")
            result["narrative"] = _as.get("narrative")
            if _vf.get("signals"):
                rk_ctx = risk.classify(ev, cfg=cfg_, profile=profile,
                                       verdict=box.get("verdict"), context=_vf)
                if int(rk_ctx.get("level", 0)) > base:
                    rk = rk_ctx
                    base = int(rk_ctx["level"])
                    result.update({"rule_level": base,
                                   "rule_level_name": LEVEL_NAME[base],
                                   "rule_id": rk.get("rule_id"),
                                   "rule_name": rk.get("rule_name"),
                                   "rule_why": rk.get("why"),
                                   "needs_review": rk.get("needs_review")})
                    result["level_raised_by_context"] = rk.get("rule_id")
            result["steps"] = _trace(msgs)
            if msgs:
                last = msgs[-1]
                result["note"] = str(getattr(last, "content", ""))[:300]
        except Exception as e:
            result["mode"] = "rule-fallback"
            result["error"] = "%s: %s" % (type(e).__name__, str(e)[:200])

    # ---- 双证据闸：复核 not_fall 想降级，必须 Agent 也看到"躺在家具上" ----
    # 2026-12-01（落地验收实测 ev1270，人工标注 real_fall）：
    # 复核只看到"脚和拖鞋"就判了 not_fall 0.8 → R-FALL-NOTFALL 直接把一条真摔
    # 降成 L1（只投 child，跳过同住人）。一张不完整的画面不足以推翻端侧的 confirmed。
    # 所以降级需要两条独立的云端证据一致：
    #   ① 复核（review.py，12 帧）判 not_fall 且置信度≥0.70、端侧没实测横躺
    #   ② Agent 独立看同一批帧，复核通过 scene_lie_on_furniture
    # 缺哪条都维持规则级别。代价是降级会更保守（躺椅子上刷手机这类不降），
    # 换来的是"真摔不会被一张脚部特写降级"。
    if rk.get("rule_id") == "R-FALL-NOTFALL":
        _names = {s.get("signal") for s in
                  ((result.get("context_verified") or {}).get("signals") or [])
                  if isinstance(s, dict)}
        if "scene_lie_on_furniture" not in _names:
            rk = dict(rk_pre_review)
            base = int(rk.get("level", 0))
            result.update({
                "rule_level": base, "rule_level_name": LEVEL_NAME[base],
                "rule_id": rk.get("rule_id"), "rule_name": rk.get("rule_name"),
                "rule_why": rk.get("why"), "needs_review": rk.get("needs_review"),
                "notfall_held": True,
                "notfall_held_why": "复核判 not_fall，但 Agent 未确认躺在家具上，"
                                    "维持规则级别（防止一张局部画面降级真摔）",
            })

    d = box.get("decision")
    if d is None:
        # 模型没给结论（或压根没跑）：用规则级别 + 模板话术，保证永远有输出
        lv = base
        tpl = {0: "已记录，无需打扰", 1: "疑似跌倒，建议看一眼画面",
               2: "确认跌倒，请立即联系住户"}
        d = {"level": lv, "action": "规则兜底：" + tpl[lv], "reason": tpl[lv]}
        result["fallback"] = True

    # B2（2026-11-30）：级别用规则表算出来的 base，话术用 Agent 写的。
    # 「级别不归模型管」不代表把它的文案也扔掉——家属话术本来就是它的合法产出。
    _as2 = box.get("assess") or {}
    if _as2.get("reason"):
        d = {"level": base,
             "action": _as2.get("action") or d["action"],
             "reason": _as2.get("reason")}
        result["copy_from_agent"] = True
    # ⚠️ 2026-11-30（B2）之后本段**已休眠**：Agent 不再输出 level，
    # d["level"] 恒等于 base，所以 `d["level"] < base` 永远不成立。
    # 保留它是因为它还记录着一条重要的历史结论（物理证据压倒单帧视觉），
    # 而且将来若有人重新让模型输出级别，这里是最后一道防线。
    # 压级这件事现在由规则表承担：R-FALL-NOTFALL（verdict=not_fall + max_trunk_deg=45）。
    # 换句话说，「端侧实测横躺时不许压级」这条语义没丢，只是从代码搬进了规则表。
    #
    # 规则是下限：模型可以上调，但不许「凭空」把 confirmed+高分降成"没事"。
    #
    # 「两者结合」裁决（2026-11-16）：verdict=not_fall（大模型看图说没摔）
    # 能不能把级别往下压，取决于端侧有没有「躯干实测横躺」的强证据：
    #   - 端侧真的测到躯干横躺（trunk_deg 有真实数值且≥45°）→ 大模型单帧
    #     not_fall 不许压级。因为端侧是用姿态关键点实测到"人横了"，这是比
    #     大模型看图更硬的物理证据。
    #   - 端侧没测到（trunk=-1，关键点缺失）→ 大模型 not_fall 可以压级
    #     （"躺沙发"的解释成立，端侧 confirmed 本身可能只是横框误判）。
    # BUG-054：判据绝不能再用 fell_from_upright——它是「上电后是否直立过」的
    # 全局历史标记，跟当前动作无关，躺沙发的人几分钟前站过、标记恒 1，必误报。
    # 真摔 vs 躺沙发的分野是 trunk_deg 有没有实际数值（真摔 76.9°/90°，躺沙发 -1）。
    # 阈值必须和 data/risk_rules.json 里 R-FALL-TEMPORAL.temporal.min_trunk_deg 一致。
    _trunk = ev.get("trunk_deg")
    _TEMPORAL_MIN_TRUNK = 45.0
    _has_temporal_evidence = (
        isinstance(_trunk, (int, float)) and _trunk >= _TEMPORAL_MIN_TRUNK
    )
    _not_fall_overrule = box.get("verdict") and (
        str(box["verdict"].get("verdict") or "").lower() == "not_fall"
    )
    if d["level"] < base:
        if not _not_fall_overrule:
            # 没有 not_fall 的视觉证据，模型不许压级 → 拉回 base
            d["level"] = base
            result["level_raised_by_rule"] = True
        elif _has_temporal_evidence:
            # 有 not_fall 但端侧实测到躯干横躺 → 不许压级，交家属
            d["level"] = base
            result["level_raised_by_rule"] = True
            result["temporal_hold"] = True
            result["temporal_why"] = (
                "端侧实测躯干倾角 %.1f°（横躺），大模型单帧 not_fall 不压级"
                % _trunk
            )
        # 其余：有 not_fall 且端侧未测到横躺 → 允许压级（躺沙发等误报场景）

    # BUG-053：level 被时序证据 hold 到 L2 时，reason 还可能是大模型基于
    # not_fall 的旧文案（"已复核为误报，人站立无碍"），导致 L2 告警却写着
    # "没事"。凡是时序证据抬级，reason/action 一律覆盖成时序语义，不能留
    # not_fall 的话术，否则家属看到 L2 告警配一句"已确认无碍"直接懵。
    if result.get("temporal_hold") or (
            d["level"] >= 2 and rk.get("rule_id") == "R-FALL-TEMPORAL"):
        d["reason"] = "端侧实测躯干横躺（%.0f°），判定跌倒，请立即确认住户状态" % _trunk
        d["action"] = "立即联系住户并在看板确认画面（躯干实测横躺判定跌倒）"

    # BUG-055：suspected（端侧自己都没确认）封顶 L1，大模型不许抬到 L2。
    # 实测 915：suspected + 旧单帧 verdict=fall 0.92 → 大模型 finalize 直接给 L2，
    # 端侧明明只说"疑似"，主机却因为一张旧图拍板短信微信告警，越权。
    # 语义边界：L2 是"惊动家属的告警"，必须建立在端侧 confirmed 之上；
    # suspected 只配"提醒看一眼"，最多 L1。端侧没确认，主机大模型不能替它确认。
    #
    # ★ 2026-12-01 夜 · 唯一例外 R-FALL-TRANSITION
    # 这条封顶在 A 测试里把一次真摔压没了：ev2160 用户真躺到地板上，
    # 端侧给了 trunk=90.0°、923ms 前还直立着（物理证据齐全），只是 score=0.340
    # 差 0.01 到阈值所以不 confirmed；云端复核看过 12 帧判 fall 0.90，
    # 规则表据此定 L2 —— 然后被这段代码打回 L1，家属只收到"疑似跌倒，看一眼"。
    #
    # 为什么这个例外不违反 BUG-055 的本意：
    #   ① 它要求的不是"模型说像跌倒"（那是 915 那条越权的来源），
    #      而是端侧**实测**躯干横躺 + 2 秒内还直立过（is_cloud_transition 三道闸）
    #   ② 云端复核必须 fall ≥0.75，低于门槛一律留在 L1
    #   ③ 不完整画面不算证据：trunk=-1 / up_ago=-1 / 超 2 秒都不进这条路径
    # 换句话说：端侧没确认，但端侧的**物理量**确认了；云端只是补上"摔倒还是上床"
    # 这个身份判断。这正是"端侧检测 + 云端兜底"该有的分工。
    _stage = str(ev.get("stage") or "").lower()
    if _stage == "suspected" and d["level"] >= 2:
        if rk.get("rule_id") == "R-FALL-TRANSITION":
            d["reason"] = ("云端复核确认跌倒（端侧实测躯干 %.0f°、%.0f 秒前还站立）"
                           % (float(_trunk or 0),
                              float(ev.get("upright_ago_ms") or 0) / 1000.0))
            d["action"] = "立即联系住户并在看板确认画面（云端已确认，端侧实测横躺）"
            result["transition_upgraded"] = True
        else:
            d["level"] = 1
            d["reason"] = "疑似跌倒（端侧未确认），请查看画面确认住户状态"
            d["action"] = "端侧仅判疑似，未确认跌倒；先查看画面确认，勿直接按告警处理"
            result["suspected_cap"] = True

    # BUG-058：uncertain（端侧明说看不清）封顶 L1，大模型不许凭图抬到 L2。
    # 实测 1180：stage=uncertain + trunk=-1（髋点缺失，端侧连"这是不是个完整
    # 的人"都拿不准），但带了 thumb → blind_no_evidence 闸没拦住 → agent 分支
    # inspect_image 多帧复核判 fall 0.78 → 大模型 finalize 直接给 L2 告警。
    # 端侧自己都说"看不清"，主机大模型凭什么在模糊画面上拍板"这是跌倒"？
    # 这跟 BUG-055（suspected 封顶）是同一层语义：L2 是"惊动家属的告警"，必须
    # 建立在端侧 confirmed 之上。uncertain 连 suspected 都不如，最多 L1。
    # 注意：uncertain 里 trunk=-1（没测到横躺），时序证据也一定不成立，所以
    # 它永远不该 L2。
    if _stage == "uncertain" and d["level"] >= 2:
        d["level"] = 1
        d["reason"] = "画面存疑（端侧未看清），请查看确认住户状态"
        d["action"] = "端侧明说看不清，主机不可凭模糊画面判跌倒；先确认画面，勿按告警处理"
        result["uncertain_cap"] = True

    result.update({"level": d["level"], "level_name": LEVEL_NAME[d["level"]],
                   "action": d["action"], "reason": d["reason"],
                   "verdict": box.get("verdict")})
    if persist:
        info: dict = {}
        _ctx = result.get("context_verified") or {}
        # scene / narrative 也必须落库。B3 要算「场景描述覆盖率」，
        # 只存 signals 的话这个指标事后根本算不出来——等于把证据丢了。
        _payload = {
            "signals": _ctx.get("signals") or [],
            "dropped": _ctx.get("dropped") or [],
            "scene": result.get("scene") or "",
            "narrative": result.get("narrative") or "",
        }
        _ctx_json = (json.dumps(_payload, ensure_ascii=False)
                     if (_payload["signals"] or _payload["dropped"] or _payload["scene"])
                     else None)
        # agent_delta：Agent 对最终级别的影响方向。+1 只有一种来源——
        # 它提出了经 SQL 复核通过的上下文信号，让规则表自己抬了级。
        # 这不是"模型抬级"，是"模型提供事实、规则表据此抬级"，两者不能混为一谈。
        _delta = 1 if result.get("level_raised_by_context") else 0
        aid = _emit_alert(conn, cfg_, ev, d["level"], d["action"], d["reason"],
                          info=info, rule=rk, context_signals=_ctx_json,
                          agent_delta=_delta)
        if aid:
            result["alert_id"] = aid
        for k in ("suppressed", "merged_into", "quiet_deferred", "suppressed_alert_id"):
            if k in info:
                result[k] = info[k]
    result["latency_ms"] = int((time.time() - t0) * 1000)
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="跌倒事件分级处置 Agent")
    ap.add_argument("--event", type=int, help="事件 id")
    ap.add_argument("--latest", action="store_true", help="取最新一条事件")
    ap.add_argument("--dry", action="store_true", help="不落库")
    ap.add_argument("--no-llm", action="store_true", help="只跑规则版")
    a = ap.parse_args()

    c = config.load()
    c.ensure_dirs()
    conn = db.open_db(c.db_path)

    if a.event:
        eid = a.event
    elif a.latest:
        r = conn.execute("SELECT id FROM events ORDER BY id DESC LIMIT 1").fetchone()
        if not r:
            print("库里没有任何事件，先跑 tools/replay_events.py 灌一批")
            return 1
        eid = r["id"]
    else:
        ap.print_help()
        return 1

    out = triage_event(conn, c, eid, use_llm=not a.no_llm, persist=not a.dry)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
