#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""eval_labeled.py —— 用人工标注算 confirmed 的 precision。

## 只能算 precision，算不了 recall

端侧没报的跌倒不会入库，**分母（所有真实跌倒）不存在**。
任何声称「recall 95%」的说法在本项目都是编的。这个脚本的每一行输出
都不许出现 recall。

## 两个口径细节（原方案没写，实测必须定）

1. **`can_not_tell` 不进分母**。图全黑、过曝、画面里没人——这不是"端侧误报"，
   也不是"真摔"，是"人眼也判不了"。把它算成误报会冤枉端侧；算成真摔会美化
   precision。正确做法是单列，并在报告里写明"另有 N 条无法判定"。

2. **precision 的分母是"可判定的 confirmed"**，不是"全部 confirmed"。
   所以输出里同时给两个数：`precision（可判定口径）` 与 `覆盖率（可判定/抽样）`，
   让读者自己判断这个数有多可信。

## 附带一算：AI 复核与人工标注的一致率

这是本项目第一个能回答「VLM 复核到底准不准」的数字。CSV 里有 verdict 列时
自动算。注意样本量小的时候，一致率高不代表复核可靠——只有 4 条 fall 的情况下，
"复核说 fall 的 4 条里有几条真是跌倒"这个问题压根答不了。

## 用法

    python -u tools/eval_labeled.py                       # 读 data/labels_min.csv
    python -u tools/eval_labeled.py --csv data/labels_done_20261130_1830.csv
    python -u tools/eval_labeled.py --csv xx.csv --by-track   # 按 track 分组看
"""
from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter, defaultdict
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent

# 「不是真摔」的标签集合。real_fall 之外都算误报，但下面两个 UNSURE 除外。
NEGATIVE = {"lie_on_furniture", "sit", "bend", "stand", "other"}
# 单列、不进 precision 分母的两类：
#   can_not_tell  —— 人眼也看不见（全黑/过曝/没人）
#   lie_on_floor  —— 人确实在地面上，但判不了是主动躺下还是跌倒（标注时遇到 ev1225：
#                    侧卧在地砖上又自己坐起来）。算误报会冤枉端侧，算真摔会美化 precision。
UNSURE = {"can_not_tell", "lie_on_floor"}
SINGLE_OUT = ["can_not_tell", "lie_on_floor"]

# 复核 verdict → 它认为「是不是跌倒」
VERDICT_POS = {"fall": True, "not_fall": False}


def pct(a: int, b: int) -> str:
    return "-" if b == 0 else "%.1f%%" % (100.0 * a / b)


def main() -> int:
    ap = argparse.ArgumentParser(description="用人工标注算 confirmed 的 precision")
    ap.add_argument("--csv", default=str(ROOT / "data" / "labels_min.csv"))
    ap.add_argument("--by-track", action="store_true", help="按 track 分组输出")
    a = ap.parse_args()

    p = Path(a.csv)
    if not p.is_absolute():
        p = (ROOT / p) if (ROOT / p).exists() else Path.cwd() / p
    if not p.exists():
        print("找不到标注文件: %s" % p)
        print("先跑 tools/build_label_set.py 生成底板，或用 --csv 指定导出的文件。")
        return 1

    rows = list(csv.DictReader(open(p, encoding="utf-8-sig")))
    total = len(rows)
    labeled = [r for r in rows if (r.get("label") or "").strip()]
    if not labeled:
        print("=== 还没有已标注的行 ===")
        print("  文件: %s（共 %d 行）" % (p.name, total))
        print()
        print("  打开 web/label.html 标注，标完点「导出 CSV」，再用 --csv 指过来。")
        print("  或者直接在 CSV 的 label 列填值：")
        print("    real_fall / lie_on_floor / lie_on_furniture / sit / bend / stand / other / can_not_tell")
        return 1

    cnt = Counter(r["label"].strip() for r in labeled)
    n = len(labeled)
    unsure = sum(cnt.get(k, 0) for k in UNSURE)
    decisive = n - unsure
    tp = cnt.get("real_fall", 0)
    fp = decisive - tp

    print("=" * 66)
    print("C1 标注集 · confirmed 跌倒的 precision")
    print("=" * 66)
    print("  文件            : %s" % p.name)
    print("  抽中总数        : %d" % total)
    print("  已标注          : %d  (%.0f%% 的抽样)" % (n, 100.0 * n / total if total else 0))
    print("  其中单列不计分  : %d  (%s)" % (unsure, pct(unsure, n)))
    for k in SINGLE_OUT:
        if cnt.get(k):
            print("      %-14s %3d" % (k, cnt[k]))
    print("  可判定          : %d" % decisive)
    print()

    print("=== 标签构成 ===")
    order = ["real_fall", "lie_on_floor", "lie_on_furniture", "sit", "bend", "stand",
             "other", "can_not_tell"]
    for k in order:
        if cnt.get(k):
            bar = "█" * max(1, int(round(28.0 * cnt[k] / n)))
            print("  %-17s %3d  %5s  %s" % (k, cnt[k], pct(cnt[k], n), bar))
    for k, v in cnt.items():
        if k not in order:
            print("  %-17s %3d  %5s  <- 未知标签，请检查拼写" % (k, v, pct(v, n)))
    print()

    print("=== precision（可判定口径）===")
    if decisive == 0:
        print("  没有可判定样本，算不了。")
    else:
        print("  真摔 / 可判定 = %d / %d = %s" % (tp, decisive, pct(tp, decisive)))
        print("  误报           = %d 条（%s）" % (fp, pct(fp, decisive)))
        if fp:
            print("  误报构成：")
            for k in ("lie_on_furniture", "sit", "bend", "stand", "other"):
                if cnt.get(k):
                    print("    %-17s %3d  (占误报 %s)" % (k, cnt[k], pct(cnt[k], fp)))
    print()
    print("  注意：这是 precision，不是准确率。")
    print("  recall 无法计算——端侧没报的跌倒不会入库，分母不存在。")
    if unsure:
        detail = "、".join("%s %d 条" % (k, cnt[k]) for k in SINGLE_OUT if cnt.get(k))
        print("  另有 %d 条已排除在分母外（%s）。" % (unsure, detail))
        if cnt.get("lie_on_floor"):
            print("  lie_on_floor 是「人确实在地面上、但判不了主动还是跌倒」，"
                  "不能算误报也不能算真摔，汇报时必须单独说明这一档。")
        else:
            print("  这些是人眼也看不见的画面，不属于端侧误报。")
    print()

    # ---- 附带：AI 复核 vs 人工标注 ----
    with_v = [r for r in labeled if (r.get("verdict") or "").strip() in VERDICT_POS]
    if with_v:
        agree = disagree = 0
        detail = Counter()
        for r in with_v:
            human_pos = r["label"].strip() == "real_fall"
            ai_pos = VERDICT_POS[r["verdict"].strip()]
            if human_pos == ai_pos:
                agree += 1
            else:
                disagree += 1
            detail[(r["verdict"].strip(), r["label"].strip())] += 1
        print("=== AI 视觉复核 vs 人工标注（%d 条同时有两边结论）===" % len(with_v))
        print("  一致   : %d  (%s)" % (agree, pct(agree, len(with_v))))
        print("  不一致 : %d  (%s)" % (disagree, pct(disagree, len(with_v))))
        print()
        print("  %-10s %-17s %s" % ("复核结论", "人工标注", "条数"))
        for (v, lb), k in sorted(detail.items(), key=lambda x: -x[1]):
            flag = "" if (VERDICT_POS[v] == (lb == "real_fall")) else "   <- 分歧"
            print("  %-10s %-17s %3d%s" % (v, lb, k, flag))
        print()
        nf = sum(1 for r in with_v if r["verdict"].strip() == "not_fall")
        nf_wrong = sum(1 for r in with_v
                       if r["verdict"].strip() == "not_fall" and r["label"].strip() == "real_fall")
        if nf:
            if nf_wrong:
                print("  复核判 not_fall 的 %d 条里，人工认为是真摔的有 %d 条"
                      % (nf, nf_wrong))
                print("  → 这 %d 条就是「复核把真摔压成误报」的漏报，属于最危险的一类错误。"
                      % nf_wrong)
            else:
                print("  复核判 not_fall 的 %d 条里，人工判真摔的 0 条"
                      % nf)
                print("  → 复核在这批样本上**没有把真摔压成误报**，压级方向是安全的。")
        fv = sum(1 for r in with_v if r["verdict"].strip() == "fall")
        if fv < 10:
            print("  复核判 fall 的只有 %d 条，样本太少，回答不了「复核说 fall 时有多准」。" % fv)
        print()

    if a.by_track:
        print("=== 按 track 分组（看场景是否单一）===")
        g = defaultdict(lambda: [0, 0, 0])
        for r in labeled:
            k = r.get("track") or "?"
            g[k][0] += 1
            if r["label"].strip() == "real_fall":
                g[k][1] += 1
            if r["label"].strip() not in UNSURE:
                g[k][2] += 1
        print("  %-8s %6s %6s %6s %s" % ("track", "已标", "真摔", "可判定", "precision"))
        for k in sorted(g):
            tot, t, dec = g[k]
            print("  %-8s %6d %6d %6d %s" % (k, tot, t, dec, pct(t, dec)))
        print()
        if len([k for k in g if k != "?"]) <= 1:
            print("  ⚠ 只有一个 track —— 这个 precision 只代表「一个住户在一个房间」的表现，")
            print("    不能外推到其他住户/房间/光照。汇报时必须说这句。")
            print()

    print("=== 汇报口径（照这个说，别加戏）===")
    print("  · 「confirmed 事件抽样 %d 条，人工标注 %d 条，其中真摔 %d 条，"
          % (total, n, tp))
    print("    precision %s（可判定口径 %d 条）」" % (pct(tp, decisive) if decisive else "-", decisive))
    print("  · 「recall 无法计算——端侧没报的跌倒不入库」")
    print("  · 「样本全部来自单一 track 的 %d 天实验数据，不构成跨场景泛化结论」"
          % len({(r.get("ts") or "")[:5] for r in labeled}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
