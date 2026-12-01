#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
review.py —— 低置信度事件的视觉复核

为什么不把判定全交给模型
------------------------
端侧已经给出结构化判据（p_fall / 躯干倾角 / 头髋关系 / 持续帧数）。
视觉复核的职责只有一个：在模型拿不准的时候，看一张图确认"这是不是一个人倒在地上"。
所以提示词里同时给出判据和图片，让模型做的是"交叉验证"，不是"从零理解画面"。

约束（来自 DeepSeek 官方文档）
------------------------------
- 支持图像的模型名是 deepseek-flash，旧名 deepseek-v4-flash-vision-exp 已退役但仍接受
- 单图 ≤32 MiB（base64 / 外链），单请求 ≤600 张，单图最多 1024 token
- 图片只允许出现在 user 消息里，放进 system 会 400

用法
----
    from server import review
    r = review.review_thumb(jpeg_bytes, ctx={"score": 0.72, "p_fall": 0.61})
    print(r)   # {"verdict": "fall"|"not_fall"|"unclear", "confidence": 0.0-1.0, ...}
"""

from __future__ import annotations

import base64
import json
import re
import time

SYSTEM_PROMPT = (
    "你是家庭看护系统的复核员。端侧模型已经给出初步判定，你的任务是看图后给出独立结论。"
    "只回答一个 JSON，不要任何其他文字。"
)

USER_TEMPLATE = (
    "这张图是从家庭摄像头截取的画面（可能较小、较暗）。端侧模型的初判如下：\n"
    "{ctx}\n\n"
    "请回答问题：画面中是否有一名人员处于倒地、躺卧在地面、或身体明显失衡下坠的状态？\n"
    "注意区分：\n"
    "- 正常站立、行走、坐着、蹲着弯腰捡东西 → 不是跌倒\n"
    "- 躺在床上或沙发上 → 不是跌倒\n"
    "- 身体横卧在地面、四肢摊开、躯干接近水平 → 是跌倒\n\n"
    "另外请说明：**这个人的躯干看得见吗？**（判断摔倒靠的是头、肩、髋，不是脚）\n"
    "- 头、肩、躯干、髋部都在画面内，腿或脚出画也算 → full\n"
    "- 躯干被裁掉或被挡住，只剩脚/手/头 → partial\n"
    "- 完全没看到人 → none\n"
    "这一项直接影响能不能采信你的结论——只看到局部时，请老实写 partial。\n\n"
    '严格按此格式输出 JSON：{{"verdict":"fall|not_fall|unclear","confidence":0到1的小数,'
    '"visible":"full|partial|none","reason":"二十字以内"}}'
)

MULTI_TEMPLATE = (
    "下面 {n} 张图来自同一个家庭摄像头，**按时间先后排列**。每张图前面标了它相对事件时刻的秒数"
    "（负数是事件之前）。端侧模型的初判如下：\n"
    "{ctx}\n\n"
    "请把这几张图当成一段过程来看。**先判「人在哪」，再判「有没有变化」——位置优先于变化。**\n"
    "第一步 · 位置（这一条压过后面所有关于变化的判断）：\n"
    "- 人横卧在**地面**上（地板、地砖、地毯、走廊）→ verdict 记 fall。\n"
    "  已经倒在地上、后面几帧还没起来，比正在倒下更危险，不要因为「看起来没变化」就写成没摔倒。\n"
    "- 人在**床、沙发、椅子**上躺卧 → verdict 记 not_fall。\n"
    "- 人站着、走着、坐着、弯腰、蹲着 → verdict 记 not_fall。\n"
    "第二步 · 变化（只在位置看不准时用来辅助）：\n"
    "- 高度逐帧下移、身体由竖直转向接近水平 → fall（trajectory 记 falling）\n"
    "- 某几帧里根本没有看到人 → trajectory 记 no_person，verdict 记 unclear\n\n"
    "判断位置时要看**身体下方和背后到底是什么**：地板/地砖的接缝、踢脚线、柜脚 → 地面；\n"
    "床单、被褥、枕头、沙发靠背和扶手 → 家具。两者分不清就写 unclear，不要猜。\n\n"
    "另外请判断：**这个人的躯干在画面里看得见吗？**（判断摔倒靠头、肩、髋，不靠脚）\n"
    "- 头、肩、躯干、髋部都在画面内；腿或脚出画也算 full\n"
    "- 躯干被画面边缘裁掉、被家具挡住，只剩脚/手/头 → partial\n"
    "- 完全没看到人 → none\n"
    "这一项决定你的结论能不能被采信：只看到局部时判 not_fall，等于替没看到的部分打包票。\n"
    "宁可写 partial，也不要猜。\n\n"
    "注意：图片可能较小、较暗。宁可写 unclear，也不要为了给结论而猜。\n\n"
    '严格按此格式输出 JSON：{{"verdict":"fall|not_fall|unclear","confidence":0到1的小数,'
    '"trajectory":"falling|already_down|upright|no_person|unclear",'
    '"visible":"full|partial|none","reason":"二十字以内"}}'
)

MAX_FRAMES = 12         # 单次最多送几张。端侧每个事件钉 12 帧（前0.4s+后2.8s），
                        # 之前只送 5 帧浪费了 7 帧；改成 12 帧让模型看到完整过程，
                        # 接近「视频」的连续感。detail=low 单图封顶 1024 token，
                        # 12 帧 prompt 约 3400 token / 6~8s，可接受（2026-11-16 定）。
_JSON_RE = re.compile(r"\{.*\}", re.S)


def _client(cfg):
    from openai import OpenAI
    return OpenAI(api_key=cfg.api_key, base_url=cfg.llm_base_url)


def _parse(text: str) -> dict:
    """模型偶尔会包 markdown 代码块，这里做一次兜底提取。"""
    m = _JSON_RE.search(text or "")
    if not m:
        return {"verdict": "unclear", "confidence": 0.0, "reason": "无法解析模型输出"}
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        return {"verdict": "unclear", "confidence": 0.0, "reason": "JSON 解析失败"}
    v = str(d.get("verdict", "unclear")).lower()
    if v not in ("fall", "not_fall", "unclear"):
        v = "unclear"
    try:
        c = float(d.get("confidence", 0.0))
    except (TypeError, ValueError):
        c = 0.0
    out = {
        "verdict": v,
        "confidence": max(0.0, min(1.0, c)),
        "reason": str(d.get("reason", ""))[:60],
    }
    # 多帧复核会多给一个 trajectory，单帧调用没有这个字段，所以按需带上，
    # 不做成必填——免得单图路径的输出结构跟着变，前端两套逻辑分叉。
    if "trajectory" in d:
        tj = str(d.get("trajectory", "unclear")).lower()
        if tj not in ("falling", "already_down", "upright", "no_person", "unclear"):
            tj = "unclear"
        out["trajectory"] = tj
    # visible（2026-12-01 加）：身体是否完整在画面里。
    # 为什么必须有这一项：实测 ev1270（人工标 real_fall）画面里只剩脚和拖鞋，
    # 复核却给了 not_fall 0.8/0.9——它不是撒谎，是只能看见脚。这种结论
    # 不能用来降低告警级别。模型没给或给了非法值时按 partial 处理（保守）。
    vis = str(d.get("visible", "partial")).lower()
    if vis not in ("full", "partial", "none"):
        vis = "partial"
    out["visible"] = vis
    return out


def review_thumb(image_bytes: bytes, ctx: dict = None, cfg=None,
                 model: str = None, timeout: float = 30.0) -> dict:
    """对一张缩略图做复核。返回结果里带 latency_ms，便于统计延迟。"""
    if cfg is None:
        from . import config
        cfg = config.load()

    b64 = base64.b64encode(image_bytes).decode("ascii")
    ctx_text = json.dumps(ctx or {}, ensure_ascii=False)

    t0 = time.time()
    try:
        resp = _client(cfg).chat.completions.create(
            model=model or cfg.llm_model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": [
                    {"type": "text", "text": USER_TEMPLATE.format(ctx=ctx_text)},
                    {"type": "image_url",
                     "image_url": {"url": "data:image/jpeg;base64," + b64, "detail": "low"}},
                ]},
            ],
            max_tokens=200,
            timeout=timeout,
        )
        text = resp.choices[0].message.content or ""
        out = _parse(text)
        out["latency_ms"] = int((time.time() - t0) * 1000)
        out["model"] = model or cfg.llm_model
        out["raw"] = text
        usage = getattr(resp, "usage", None)
        if usage is not None:
            out["tokens"] = {
                "prompt": getattr(usage, "prompt_tokens", None),
                "completion": getattr(usage, "completion_tokens", None),
            }
        return out
    except Exception as e:
        return {
            "verdict": "unclear",
            "confidence": 0.0,
            "reason": "%s: %s" % (type(e).__name__, str(e)[:120]),
            "latency_ms": int((time.time() - t0) * 1000),
            "model": model or cfg.llm_model,
            "error": True,
        }


def pick_frames(items, limit: int = MAX_FRAMES):
    """从一段帧里均匀挑 limit 张，且尽量把"事件前后各一侧"都覆盖到。

    items 是 [(t_seconds, payload), ...]，按 t 升序。t=0 是事件时刻。
    均匀抽样而不是只取前几张：只取前面几张的话，事件之后的画面对模型完全不可见，
    而"跌倒后是否还躺着不动"恰恰是判断真摔与惊吓站起的关键。

    抽到重复下标时去重，宁可少送一张，也不要把同一帧送两遍浪费 token。
    """
    if not items:
        return []
    if len(items) <= limit:
        return list(items)
    n = len(items)
    # 端点都要到：i 从 0 到 n-1 均匀铺开
    idx = sorted({int(round(i * (n - 1) / (limit - 1))) for i in range(limit)})
    return [items[i] for i in idx]


def review_frames(frames, ctx: dict = None, cfg=None,
                  model: str = None, timeout: float = 60.0,
                  limit: int = MAX_FRAMES) -> dict:
    """一次送多帧做复核，让模型看"过程"而不是"一张定帧"。

    frames: [(相对事件时刻的秒数, jpeg_bytes), ...]，顺序随便，内部会按时间排。
            也接受 [{"t": -2.0, "bytes": b"..."}, ...]。

    为什么多帧比单帧强：端侧钉下的帧是「前 2 s + 后 2 s」，单看其中一张，
    "躺在地上"和"蹲着捡东西"在低分辨率下几乎无法区分；但连起来看，
    一个是从站立位逐帧下移，一个是高度基本不变。这是模型能抓住的差异。

    超时给到 60 s：5 张图输入 token 明显变大，按实测单图 1.1~3.9 s 推算，
    再多也会落在 10 s 量级，60 s 是防抽风的兜底，不是预期耗时。
    """
    if cfg is None:
        from . import config
        cfg = config.load()

    norm = []
    for f in frames or []:
        if isinstance(f, dict):
            t = float(f.get("t", 0.0))
            b = f.get("bytes") or b""
        else:
            t, b = float(f[0]), f[1]
        if b:
            norm.append((t, b))
    norm.sort(key=lambda x: x[0])
    norm = pick_frames(norm, limit=limit)

    if not norm:
        return {"verdict": "unclear", "confidence": 0.0,
                "reason": "没有可用帧", "frames_used": 0,
                "latency_ms": 0, "model": model or cfg.llm_model, "error": True}

    ctx_text = json.dumps(ctx or {}, ensure_ascii=False)
    header = MULTI_TEMPLATE.format(n=len(norm), ctx=ctx_text)

    content = [{"type": "text", "text": header}]
    for i, (t, b) in enumerate(norm, 1):
        content.append({"type": "text", "text": "第 %d/%d 张，t=%+.1f 秒：" % (i, len(norm), t)})
        content.append({
            "type": "image_url",
            "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(b).decode("ascii"),
                          "detail": "low"},
        })

    t0 = time.time()
    try:
        resp = _client(cfg).chat.completions.create(
            model=model or cfg.llm_model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": content},
            ],
            max_tokens=200,
            timeout=timeout,
        )
        text = resp.choices[0].message.content or ""
        out = _parse(text)
        out["latency_ms"] = int((time.time() - t0) * 1000)
        out["model"] = model or cfg.llm_model
        out["frames_used"] = len(norm)
        out["frame_ts"] = [round(t, 2) for t, _ in norm]
        out["raw"] = text
        usage = getattr(resp, "usage", None)
        if usage is not None:
            out["tokens"] = {
                "prompt": getattr(usage, "prompt_tokens", None),
                "completion": getattr(usage, "completion_tokens", None),
            }
        return out
    except Exception as e:
        return {
            "verdict": "unclear",
            "confidence": 0.0,
            "reason": "%s: %s" % (type(e).__name__, str(e)[:120]),
            "latency_ms": int((time.time() - t0) * 1000),
            "model": model or cfg.llm_model,
            "frames_used": len(norm),
            "error": True,
        }


def load_event_frames(names, ts, thumbs_dir, limit: int = MAX_FRAMES):
    """把事件钉下的帧读成 [(相对秒数, jpeg 字节), ...]，按时间升序。

    api 的复核接口和 agent 的 inspect_image 工具都要这套逻辑，所以放这儿共用，
    免得两边各写一份之后行为分叉（一处按原名读、一处按序号估，结论就会不一样）。

    只挑 limit 张再读盘：13 帧全读约 200 KB，没必要。
    老事件没有 frames_ts 时按「前 2 s + 后 2 s」等间隔近似——精度差一点，
    但先后顺序不错，而顺序才是判断"人是否越来越低"的关键。
    """
    from pathlib import Path as _P

    names = list(names or [])
    if not names:
        return []
    ts = list(ts or [])
    if len(ts) != len(names):
        n = len(names)
        ts = [-2.0 + 4.0 * i / (n - 1) if n > 1 else 0.0 for i in range(n)]

    items = sorted(((float(t), nm) for t, nm in zip(ts, names)), key=lambda x: x[0])
    items = pick_frames(items, limit=limit)

    out = []
    thumbs_dir = _P(thumbs_dir)
    for t, nm in items:
        p = thumbs_dir / _P(str(nm)).name
        if not p.exists():
            continue
        try:
            out.append((t, p.read_bytes()))
        except OSError:
            continue
    return out


def review_text_only(ctx: dict, cfg=None, model: str = None) -> dict:
    """降级路径：没有图时，只依据判据让模型给一句话判断。"""
    if cfg is None:
        from . import config
        cfg = config.load()
    t0 = time.time()
    try:
        resp = _client(cfg).chat.completions.create(
            model=model or cfg.llm_model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": USER_TEMPLATE.format(
                    ctx=json.dumps(ctx, ensure_ascii=False)).replace("看图后", "依据这些判据")},
            ],
            max_tokens=200,
        )
        text = resp.choices[0].message.content or ""
        out = _parse(text)
        out["latency_ms"] = int((time.time() - t0) * 1000)
        out["raw"] = text
        return out
    except Exception as e:
        return {"verdict": "unclear", "confidence": 0.0,
                "reason": "%s: %s" % (type(e).__name__, str(e)[:120]),
                "latency_ms": int((time.time() - t0) * 1000), "error": True}
