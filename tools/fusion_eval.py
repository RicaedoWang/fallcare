#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fusion_eval.py —— 四判据融合的批量离线评估（M5a 验收用）

为什么还要单独写一个
--------------------
`edge-k230d/fall_fusion.py` 里自带 8 条合成序列的评估，够证明"逻辑按设计工作"，
但撑不起简历上的误报率 —— 8 条样本里错 1 条就是 12.5% 的误差，任何面试官都会
追问"你这个数怎么来的"。

本工具造 4 组 × 20 条 = 80 条序列，每条带独立的随机扰动（关键点抖动、模型分数
抖动、动作起始时刻、动作时长、倒地姿态细分），跑出混淆矩阵、召回率、误报数、
以及告警延迟的 P50/P95。

必须说清的口径
--------------
**输入仍然是人工构造的关键点，不是真机采集的视频。** 它验证的是判定逻辑在参数
扰动下的鲁棒性，不等于真实场景精度。真实精度要等 M5b 上板采数之后才有。
简历上写这两个数字时必须带这个前缀，否则就是编数字。

用法
----
    python tools/fusion_eval.py                 # 80 条，固定种子
    python tools/fusion_eval.py --per 50        # 每组 50 条（200 条总量）
    python tools/fusion_eval.py --csv out.csv   # 顺带导出明细
    python tools/fusion_eval.py --seed 7
"""

import argparse
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "edge-k230d"))

from fall_fusion import (          # noqa: E402
    FallJudge, NOSE, L_EAR, R_EAR, L_SH, R_SH, L_HIP, R_HIP,
    L_KNEE, R_KNEE, L_ANKLE, R_ANKLE, KPT_CONF_TH,
)

# --------------------------------------------------------------------------
# 姿态构造：与 fall_fusion 里那套一致，但接受扰动参数
# --------------------------------------------------------------------------
def build(sh, hp, head, ankle=None, conf=0.92, jitter=0.0, rng=None):
    """按肩/髋/头/踝拼 17 点关键点。jitter>0 时给每个点加高斯抖动。"""
    k = [(0.0, 0.0, 0.0)] * 17

    def j(v):
        if jitter <= 0 or rng is None:
            return v
        return v + rng.gauss(0.0, jitter)

    k[NOSE] = (j(head[0]), j(head[1]), conf)
    k[L_EAR] = (j(head[0] - 0.01), j(head[1]), conf * 0.95)
    k[R_EAR] = (j(head[0] + 0.01), j(head[1]), conf * 0.95)
    k[L_SH] = (j(sh[0] - 0.04), j(sh[1]), conf)
    k[R_SH] = (j(sh[0] + 0.04), j(sh[1]), conf)
    k[L_HIP] = (j(hp[0] - 0.03), j(hp[1]), conf)
    k[R_HIP] = (j(hp[0] + 0.03), j(hp[1]), conf)

    if ankle is None:
        ax, ay = hp[0], hp[1] + (hp[1] - sh[1])
    else:
        ax, ay = ankle
    k[L_ANKLE] = (j(ax - 0.03), j(ay), conf)
    k[R_ANKLE] = (j(ax + 0.03), j(ay), conf)
    k[L_KNEE] = (j((hp[0] + ax) * 0.5), j((hp[1] + ay) * 0.5), conf * 0.9)
    k[R_KNEE] = (j((hp[0] + ax) * 0.5), j((hp[1] + ay) * 0.5), conf * 0.9)
    return k


def stand(rng=None, jitter=0.0):
    return build((0.50, 0.30), (0.50, 0.60), (0.50, 0.22), jitter=jitter, rng=rng)


def walk(rng=None, jitter=0.0):
    dx = rng.uniform(-0.06, 0.06) if rng else 0.0
    return build((0.46 + dx, 0.31), (0.50, 0.60), (0.44 + dx, 0.23),
                 jitter=jitter, rng=rng)


# ---- 第一组：跌倒（细分侧躺/俯卧/仰卧，倒地方向随机）----
def fallen(rng, jitter=0.0):
    kind = rng.choice(["side", "prone", "supine"])
    cx = rng.uniform(0.40, 0.60)
    if kind == "side":                 # 侧躺：躯干水平，腿朝一侧摊开
        sh, hp, head, ank = (cx - 0.16, 0.70), (cx + 0.00, 0.72), (cx - 0.24, 0.70), (cx + 0.14, 0.735)
    elif kind == "prone":              # 俯卧：整体更扁，头略低
        sh, hp, head, ank = (cx - 0.14, 0.73), (cx + 0.02, 0.74), (cx - 0.22, 0.745), (cx + 0.18, 0.745)
    else:                              # 仰卧：躯干水平，腿伸直
        sh, hp, head, ank = (cx - 0.15, 0.68), (cx + 0.01, 0.70), (cx - 0.23, 0.675), (cx + 0.16, 0.705)
    return build(sh, hp, head, ankle=ank, jitter=jitter, rng=rng)


# ---- 第二组：坐下（椅子/沙发/地板/深蹲，最难的一组）----
def sit(rng, jitter=0.0):
    kind = rng.choice(["chair", "sofa", "floor", "squat"])
    if kind == "chair":                # 正常坐椅子，躯干仍竖直，腿垂下
        sh, hp, head = (0.50, 0.46), (0.50, 0.62), (0.50, 0.38)
        ank = (0.55, 0.78)
    elif kind == "sofa":               # 沙发后仰，躯干略斜
        sh, hp, head = (0.46, 0.50), (0.52, 0.63), (0.44, 0.42)
        ank = (0.58, 0.80)
    elif kind == "floor":              # 直接坐地板上：髋很低、腿前伸 —— 几何上最容易误报
        sh, hp, head = (0.46, 0.72), (0.52, 0.80), (0.44, 0.66)
        ank = (0.66, 0.86)
    else:                              # 深蹲：髋下沉但躯干竖直、脚在正下方
        sh, hp, head = (0.50, 0.52), (0.50, 0.74), (0.50, 0.44)
        ank = (0.51, 0.88)
    return build(sh, hp, head, ankle=ank, jitter=jitter, rng=rng)


# ---- 第三组：弯腰捡东西（角度随机 40°~88°，含擦地、系鞋带）----
def bend(rng, jitter=0.0):
    ang = rng.uniform(40.0, 88.0)      # 弯腰幅度
    import math
    r = 0.30                           # 躯干长
    dx = r * math.sin(math.radians(ang))
    dy = r * math.cos(math.radians(ang))
    sh = (0.50, 0.30)
    hp = (sh[0] + dx * 0.35, sh[1] + dy * 0.35)   # 髋基本不动
    head = (sh[0] + dx * 0.9, sh[1] + dy * 0.9 - 0.02)
    ank = (0.50, 0.90)
    return build(sh, hp, head, ankle=ank, jitter=jitter, rng=rng)


# ---- 第四组：躺沙发（已知同形，故意留着量它到底多能误报）----
def sofa(rng, jitter=0.0):
    cx = rng.uniform(0.36, 0.44)
    sh, hp, head, ank = (cx + 0.16, 0.70), (cx, 0.70), (cx + 0.22, 0.71), (cx - 0.20, 0.71)
    return build(sh, hp, head, ankle=ank, jitter=jitter, rng=rng)


# --------------------------------------------------------------------------
# 序列生成
# --------------------------------------------------------------------------
def make_series(pose_fn, should_alert, rng, n_frames=None, jitter=None):
    """造一条完整序列。先站一会儿，再切到目标姿态（跌倒/坐下/弯腰需要这个过程，
    躺沙发直接就是躺着）。"""
    n = n_frames or rng.randint(35, 60)
    jit = jitter if jitter is not None else rng.uniform(0.002, 0.012)
    if pose_fn is sofa:
        switch_at = 0                  # 一开始就躺着
    else:
        switch_at = rng.randint(5, n // 2)

    p_before = rng.uniform(0.03, 0.18)
    if pose_fn is fallen:
        p_after = rng.uniform(0.55, 0.95)
    elif pose_fn is bend:
        p_after = rng.uniform(0.35, 0.75)      # 弯腰模型分不低，这正是难点
    elif pose_fn is sit:
        p_after = rng.uniform(0.12, 0.45)
    else:
        p_after = rng.uniform(0.45, 0.70)
    wob = rng.uniform(0.01, 0.05)
    import math
    frames = []
    for i in range(n):
        if i < switch_at:
            frames.append((stand(rng, jit * 0.6), max(0.0, p_before + wob * math.sin(i * 1.3))))
        else:
            frames.append((pose_fn(rng, jit), min(1.0, p_after + wob * math.cos(i * 0.9))))
    return frames, switch_at


GROUPS = [
    ("跌倒",       fallen, True),
    ("坐下",       sit,    False),
    ("弯腰捡东西",  bend,   False),
    ("躺沙发",     sofa,   False),
]


def run_once(pose_fn, rng, judge_kw=None):
    frames, switch_at = make_series(pose_fn, None, rng)
    judge = FallJudge(**(judge_kw or {}))
    first_alert = None
    n_alert = 0
    n_recover = 0
    last_score = 0.0
    for i, (k, p) in enumerate(frames):
        e = judge.feed(k, p, now_ms=i * 33, track=1)
        last_score = judge.diag.get("score", 0.0)
        if e:
            if e["stage"] == "confirmed":
                n_alert += 1
                if first_alert is None:
                    first_alert = i - switch_at if switch_at else i
            elif e["stage"] == "recovered":
                n_recover += 1
    return {
        "alert": n_alert > 0, "n_alert": n_alert, "n_recover": n_recover,
        "delay": first_alert, "frames": len(frames), "switch_at": switch_at,
        "last_score": last_score,
    }


def pct(values, q):
    """简单分位数（nearest-rank），样本量小时比插值法诚实。"""
    if not values:
        return None
    v = sorted(values)
    idx = int(round((len(v) - 1) * q))
    return v[idx]


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--per", type=int, default=20, help="每组条数")
    ap.add_argument("--seed", type=int, default=20261111)
    ap.add_argument("--csv", default="")
    a = ap.parse_args()

    rng = random.Random(a.seed)
    rows = []
    for gname, fn, should in GROUPS:
        for i in range(a.per):
            r = run_once(fn, rng)
            r.update(group=gname, should=should, idx=i)
            rows.append(r)

    print("=" * 88)
    print("四判据融合 · 批量离线评估")
    print("=" * 88)
    print("口径声明：输入为**人工构造的关键点序列**（带随机扰动），非真机采集。")
    print("          本表衡量判定逻辑在参数扰动下的鲁棒性，不等于真实场景精度。")
    print("          真实精度需 M5b 上板采数后才有，简历引用必须带此前缀。")
    print("-" * 88)
    print("每组 %d 条，共 %d 条，随机种子 %d" % (a.per, len(rows), a.seed))
    print("-" * 88)
    print("%-14s %-8s %-10s %-10s %-12s %s" %
          ("场景", "应告警", "条数", "告警条数", "误报/漏报", "告警延迟(帧) P50/P95"))
    print("-" * 88)

    tp = fp = tn = fn_ = 0
    for gname, gfn, should in GROUPS:
        sub = [r for r in rows if r["group"] == gname]
        alerted = [r for r in sub if r["alert"]]
        delays = [r["delay"] for r in sub if r["delay"] is not None]
        if should:
            tp += len(alerted)
            fn_ += len(sub) - len(alerted)
            err = "漏报 %d" % (len(sub) - len(alerted))
        else:
            fp += len(alerted)
            tn += len(sub) - len(alerted)
            err = "误报 %d" % len(alerted)
        d50 = pct(delays, 0.50)
        d95 = pct(delays, 0.95)
        print("%-16s %-10s %-12d %-12d %-14s %s" % (
            gname, "是" if should else "否", len(sub), len(alerted), err,
            ("%s / %s" % (d50, d95)) if delays else "-"))

    print("-" * 88)
    prec = tp / (tp + fp) if (tp + fp) else 0.0
    rec = tp / (tp + fn_) if (tp + fn_) else 0.0
    f1 = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0
    print("TP=%d FP=%d TN=%d FN=%d" % (tp, fp, tn, fn_))
    print("precision=%.3f  recall=%.3f  F1=%.3f  误报率=%.3f (FP/%d)"
          % (prec, rec, f1, fp / float(tn + fp) if (tn + fp) else 0.0, len(rows)))

    # M5a 验收线
    print("-" * 88)
    ok_recall = rec >= 0.90
    sit_fp = len([r for r in rows if r["group"] == "坐下" and r["alert"]])
    ok_sit = sit_fp <= 1 if a.per == 20 else sit_fp <= max(1, a.per * 0.05)
    print("M5a 验收：召回 %.3f ≥ 0.90 ? %s ｜ 坐下误报 %d 条 ≤ 1 ? %s"
          % (rec, "通过" if ok_recall else "未过", sit_fp,
             "通过" if ok_sit else "未过"))

    # 分组归因
    print("-" * 88)
    print("按场景细看误报来源：")
    for gname, gfn, should in GROUPS:
        if should:
            continue
        sub = [r for r in rows if r["group"] == gname and r["alert"]]
        if sub:
            sc = [r["last_score"] for r in sub]
            print("  %s：%d/%d 条被误报，末帧 score 区间 %.2f~%.2f"
                  % (gname, len(sub), a.per, min(sc), max(sc)))
        else:
            print("  %s：0/%d 条误报" % (gname, a.per))

    if a.csv:
        import csv
        with open(a.csv, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["group", "idx", "should_alert", "alerted", "n_alert",
                        "n_recover", "delay_frames", "frames", "switch_at", "last_score"])
            for r in rows:
                w.writerow([r["group"], r["idx"], r["should"], r["alert"],
                            r["n_alert"], r["n_recover"],
                            "" if r["delay"] is None else r["delay"],
                            r["frames"], r["switch_at"], round(r["last_score"], 3)])
        print("-" * 88)
        print("明细已导出：%s" % a.csv)

    print("=" * 88)
    return 0 if (ok_recall and ok_sit) else 1


if __name__ == "__main__":
    sys.exit(main())
