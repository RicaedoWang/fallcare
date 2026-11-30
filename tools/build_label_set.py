#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""build_label_set.py —— 为 C1 标注集抽样，产出待标注数据。

## 为什么需要这个脚本，而不是一行 SQL

方案原稿写的是「从 170 条 confirmed 有图事件里随机抽 100 条」。实测这一步有三个坑：

1. **170 条里有 31 条根本无图**。早期事件（11-11 那批）的 `thumb_path` 是
   `4_2.jpg` 这种 track_frame 老命名，文件早就不在了；`frames_json` 里的帧
   也是同名格式，同样没有。**只剩 139 条能看**。拿 170 当分母会虚增样本量。

2. **必须提供多帧，不能只给一张缩略图**。跌倒的判断依据是「立 → 横」的过程，
   单帧看不出弯腰和摔倒的区别。实测每事件重裁后中位 21 帧，取 8 帧均匀采样
   足够看清，又不会把标注页撑爆。

3. **抽样必须固定 seed 且记录未抽中的部分**。139 条抽 100 条，剩下 39 条不是
   "不需要"，是"第二批"。把 holdout 一起写进产物，后面扩样本时不用重新算。

## 输出

| 文件 | 用途 |
|---|---|
| `data/label_set.json` | 标注页读它：事件元数据 + 每条的帧文件名 |
| `data/labels_min.csv` | 人工填 label 的底板；`eval_labeled.py` 读它算 precision |

`label_set.json` 不进 git（在 `data/*` 忽略规则内），因为含住户画面路径。

## 用法

    python -u tools/build_label_set.py              # 抽 100 条（seed 固定）
    python -u tools/build_label_set.py --n 60       # 少抽一点先试水
    python -u tools/build_label_set.py --dry        # 只看池子构成，不写文件
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
SEED = 20261130
FRAMES_PER_EVENT = 8      # 每条取几帧给标注页看。8 帧足以看清「立→横」过程
DB = ROOT / "data" / "fallcare.db"
THUMBS = ROOT / "data" / "thumbs"
OUT_JSON = ROOT / "data" / "label_set.json"
OUT_CSV = ROOT / "data" / "labels_min.csv"

# 标签体系（2026-11-30 标注时从 5 个扩到 8 个）。
#
# 为什么原方案的 5 个不够用：实际标注到第 68 条时遇到 ev1225 —— 人侧卧在**地砖**上
# （有踢脚线和柜子，不是床），但第 2~6 帧又自己坐了起来，随后躺回去。
# 标 real_fall 会冤枉（人能动、可能主动躺下），标 lie_on_furniture 又是错的（不在家具上），
# 标 other 会丢掉"确实在地面"这个最关键的证据。
#
# 所以拆出 lie_on_floor 单列：**躺/坐在地面上，但无法判断主动还是跌倒**。
# 它和 can_not_tell 一样**不进 precision 分母**，但必须单独报数——
# 「有 N 条躺在地面但判不了」和「全部判清楚了」是完全不同的两句话。
LABELS = {
    "real_fall":        "真摔：有倒地过程，或倒地后起不来",
    "lie_on_floor":     "躺在/坐在地面上，判不了主动还是跌倒（单列）",
    "lie_on_furniture": "躺/靠在沙发或床上（误报）",
    "sit":              "坐着或半躺坐着（误报）",
    "bend":             "弯腰、蹲下、系鞋带（误报）",
    "stand":            "站立或走动（误报）",
    "other":            "以上都不像（凑近镜头、空镜、宠物）",
    "can_not_tell":     "看不清：全黑、过曝、画面里没有人",
}


def load_pool(conn) -> list[dict]:
    """取可标注的池子：必须有至少一帧能在磁盘上找到。"""
    rows = [dict(r) for r in conn.execute(
        "SELECT id, track, stage, score, trunk_deg, received_at, thumb_path, "
        "       frames_json, frames_ts, upright_ago_ms "
        "FROM events WHERE type='fall' AND stage='confirmed' "
        "  AND thumb_path IS NOT NULL AND thumb_path!='' ORDER BY id")]

    pool, dropped = [], []
    for r in rows:
        try:
            names = json.loads(r["frames_json"] or "[]")
        except (json.JSONDecodeError, TypeError):
            names = []
        try:
            tss = json.loads(r["frames_ts"] or "[]")
        except (json.JSONDecodeError, TypeError):
            tss = []
        present = []
        for i, n in enumerate(names):
            p = THUMBS / Path(str(n).replace("\\", "/")).name
            if p.exists():
                present.append((p.name, tss[i] if i < len(tss) else None))
        if not present:
            # 连一帧都没有 —— 无法标注，直接排除（不是"暂时跳过"）
            dropped.append({"id": r["id"], "thumb_path": r["thumb_path"],
                            "why": "thumb 与全部帧文件均不存在"})
            continue
        r["_frames"] = present
        pool.append(r)
    return pool, dropped


def pick_frames(items: list[tuple], k: int = FRAMES_PER_EVENT) -> list[dict]:
    """从 [(文件名, 相对秒数), ...] 里均匀采样 k 帧。

    为什么不取前 k 帧：重裁后窗口是「事件前 3~6 秒 + 后 3 秒」，前几帧往往是
    站着的时候，倒地过程在中间偏后。均匀采样才能把「立 → 横」都覆盖到。

    为什么必须带偏移量：标注时看到 8 张图，得知道哪张在倒地前、哪张在倒地后，
    否则「这人怎么一会儿站一会儿躺」会看懵。偏移缺失时留 None，页面显示「?」。
    """
    n = len(items)
    if n <= k:
        idx = list(range(n))
    else:
        step = (n - 1) / (k - 1)
        idx = sorted({int(round(i * step)) for i in range(k)})
    out = []
    for i in idx:
        name, t = items[i]
        out.append({"file": name,
                    "t": (round(float(t), 2) if isinstance(t, (int, float)) else None),
                    "i": i})
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="C1 标注集抽样")
    ap.add_argument("--n", type=int, default=100, help="抽多少条（默认 100）")
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--dry", action="store_true", help="只看池子构成，不写文件")
    a = ap.parse_args()

    if not DB.exists():
        print("找不到数据库: %s" % DB)
        return 1
    conn = sqlite3.connect(str(DB))
    conn.row_factory = sqlite3.Row

    pool, dropped = load_pool(conn)

    # 复核结论：标注时要参考（但不能被它带偏，见下方提示）
    verdicts = {}
    for r in conn.execute("SELECT event_id, verdict, confidence FROM verdicts ORDER BY id"):
        verdicts[int(r["event_id"])] = (r["verdict"], float(r["confidence"] or 0))

    print("=" * 74)
    print("C1 标注集抽样")
    print("=" * 74)
    print("  confirmed 有 thumb_path 的事件 : %d" % (len(pool) + len(dropped)))
    print("  其中无图、无法标注（已排除）   : %d" % len(dropped))
    print("  可标注池子                     : %d" % len(pool))
    print()
    print("=== 池子构成（这决定了 precision 能代表什么）===")

    def dist(key, label):
        c = Counter(r[key] for r in pool)
        print("  %s:" % label)
        for k, v in sorted(c.items(), key=lambda x: -x[1])[:6]:
            print("    %-14s %3d  (%.0f%%)" % (k, v, 100.0 * v / len(pool)))

    dist("track", "track（≥1 个住户才有多 track）")
    days = Counter(datetime.fromtimestamp(r["received_at"] / 1000).strftime("%m-%d")
                   for r in pool if r["received_at"])
    print("  日期:")
    for k, v in sorted(days.items()):
        print("    %-14s %3d  (%.0f%%)" % (k, v, 100.0 * v / len(pool)))

    nv = Counter()
    for r in pool:
        vd = verdicts.get(r["id"])
        nv[vd[0] if vd else "无复核"] += 1
    print("  已有视觉复核结论:")
    for k, v in sorted(nv.items(), key=lambda x: -x[1]):
        print("    %-14s %3d  (%.0f%%)" % (k, v, 100.0 * v / len(pool)))

    tr = [r["trunk_deg"] for r in pool if r["trunk_deg"] is not None]
    print("  躯干角:")
    print("    trunk>=45      %3d  (%.0f%%)" % (sum(1 for x in tr if x >= 45),
                                              100.0 * sum(1 for x in tr if x >= 45) / len(tr)))
    print("    trunk<0(未测)  %3d  (%.0f%%)" % (sum(1 for x in tr if x < 0),
                                              100.0 * sum(1 for x in tr if x < 0) / len(tr)))
    print()
    under = min(a.n, len(pool))
    if under < a.n:
        print("  ⚠ 池子只有 %d 条，抽不满 %d 条，按池子上限执行" % (len(pool), a.n))
        print()

    if a.dry:
        print("--dry：不写文件。")
        return 0

    random.seed(a.seed)
    pick = random.sample(pool, under)
    picked_ids = {r["id"] for r in pick}
    holdout = [r for r in pool if r["id"] not in picked_ids]

    events = []
    for r in pick:
        frames = pick_frames(r["_frames"], FRAMES_PER_EVENT)
        vd = verdicts.get(r["id"])
        events.append({
            "id": r["id"],
            "ts": r["received_at"],
            "ts_str": (datetime.fromtimestamp(r["received_at"] / 1000).strftime("%m-%d %H:%M:%S")
                       if r["received_at"] else ""),
            "track": r["track"],
            "score": r["score"],
            "trunk_deg": r["trunk_deg"],
            "upright_ago_ms": r["upright_ago_ms"],
            "verdict": ({"verdict": vd[0], "confidence": vd[1]} if vd else None),
            "frames": frames,
            "n_frames": len(r["_frames"]),
        })

    payload = {
        "meta": {
            "seed": a.seed,
            "built_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "pool_size": len(pool),
            "picked": len(events),
            "holdout": len(holdout),
            "dropped_no_image": len(dropped),
            "frames_per_event": FRAMES_PER_EVENT,
            "labels": LABELS,
            "note": ("precision 分母 = 本文件全部已标注且非 can_not_tell 的条数。"
                     "不能算 recall：端侧没报的跌倒不入库，分母不存在。"),
        },
        "events": events,
        "dropped": dropped,
        "holdout_ids": [r["id"] for r in holdout],
    }
    OUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    with open(OUT_CSV, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["event_id", "ts", "score", "trunk_deg", "verdict", "confidence",
                    "label", "note"])
        for e in events:
            vd = e["verdict"] or {}
            w.writerow([e["id"], e["ts_str"], e["score"], e["trunk_deg"],
                        vd.get("verdict", ""), vd.get("confidence", ""), "", ""])

    print("=== 抽样完成 ===")
    print("  抽中        : %d 条  -> %s" % (len(events), OUT_JSON.relative_to(ROOT)))
    print("  待填 CSV    : %d 行  -> %s" % (len(events), OUT_CSV.relative_to(ROOT)))
    print("  留作第二批  : %d 条（id 已记在 json 的 holdout_ids）" % len(holdout))
    print()
    print("  抽中样本的构成（用于判断代表性）:")
    c2 = Counter()
    for e in events:
        c2[(e["verdict"] or {}).get("verdict", "无复核")] += 1
    for k, v in sorted(c2.items(), key=lambda x: -x[1]):
        print("    %-12s %3d" % (k, v))
    print()
    print("  下一步：打开 web/label.html 标注（见 docs 里的 C1 说明）")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
