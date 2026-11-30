#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""prune_thumbs.py —— 清理 data/thumbs 下无人引用的抓拍帧。

三条硬规则（任何一条被违反，都是在毁证据）：
1. 被 events.thumb_path / events.frames_json 引用的文件，永不删除。
   删了等于毁掉家属申诉误报时的证据，也等于让回放页 404。
2. 默认 dry-run，只打印将要删什么；--apply 才真删。
3. 只删修改时间早于 --keep-days 的文件，避免删掉正在写入的帧。

用法：
    python -u tools/prune_thumbs.py                       # 看一眼会删多少（保留 30 天内的）
    python -u tools/prune_thumbs.py --keep-days 0         # 连今天写的孤儿也一起统计
    python -u tools/prune_thumbs.py --keep-days 0 --apply # 真删（不可逆，先备份）

注意：本脚本只处理「无人引用」这一种浪费。
2026-11-28 实测：目录 69824 个文件里 69596 个被引用，孤儿只有 228 个（0.4 MB）。
1.1 GB 的主体是 11-16 那批「事件前 40 秒环形缓冲」的帧（改造前遗留，跨度中位 40.8 秒），
清孤儿救不了它。要省那部分空间得按回放窗口重裁历史帧，见 --analyze-window。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent

#: 回放需要的窗口（秒）。与 server/camera.py::capture_event 的 stage 分档一致：
#: confirmed/suspected 前 3 秒、uncertain 前 6 秒，后段一律 3 秒。
#: 这里取最宽的一档，宁可多留一秒，也不把「刚要倒」的第一帧裁掉。
TRIM_BEFORE_S = 6.0
TRIM_AFTER_S = 3.0


def referenced_names(db_path: Path) -> set:
    """扫描 events 表，收集所有被引用的文件名（只取 basename）。

    为什么只比 basename：库里存的是相对/绝对路径混着的写法，磁盘上则是平的
    一个目录。按 basename 匹配对两种写法都成立，也不会因为盘符变化失配。
    """
    names = set()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        for r in conn.execute("SELECT thumb_path, frames_json FROM events"):
            tp = r["thumb_path"]
            if tp:
                names.add(Path(str(tp)).name)
            raw = r["frames_json"]
            if raw:
                try:
                    for n in json.loads(raw):
                        if n:
                            names.add(Path(str(n)).name)
                except (ValueError, TypeError):
                    pass
    finally:
        conn.close()
    return names


def analyze_window(db_path: Path, thumbs_dir: Path) -> None:
    """只读统计：如果按回放窗口重裁历史帧，能省多少。

    不删任何东西，纯算账。判据是 frames_ts 里每帧相对事件的秒数：
    落在 [-6, +3] 之外的帧，回放永远播不到（播放器按 frames_ts 排序、播一轮不循环），
    留着只占磁盘。
    """
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    tot = dropped = 0
    bytes_dropped = 0
    affected = 0
    try:
        for r in conn.execute(
                "SELECT id, frames_json, frames_ts FROM events "
                "WHERE frames_json IS NOT NULL AND frames_json != '[]'"):
            try:
                names = json.loads(r["frames_json"] or "[]")
                ts = json.loads(r["frames_ts"] or "[]")
            except (ValueError, TypeError):
                continue
            if not names or len(ts) != len(names):
                # 没有 frames_ts 的老事件无法判定先后，一律不碰（宁可少省，不可错删）
                continue
            out = [n for n, t in zip(names, ts) if not (-TRIM_BEFORE_S <= t <= TRIM_AFTER_S)]
            if not out:
                continue
            affected += 1
            tot += len(names)
            dropped += len(out)
            for n in out:
                p = thumbs_dir / Path(str(n)).name
                try:
                    bytes_dropped += p.stat().st_size
                except OSError:
                    pass
    finally:
        conn.close()

    print()
    print("【只读统计】按回放窗口 [-%.0fs, +%.0fs] 重裁历史帧" % (TRIM_BEFORE_S, TRIM_AFTER_S))
    print("  涉及事件        : %d 条" % affected)
    print("  现有帧总数      : %d" % tot)
    print("  窗口外的帧      : %d 个 / %.1f MB" % (dropped, bytes_dropped / 1048576.0))
    print("  说明：这只是收益上限。真要执行需要同步改写 frames_json/frames_ts，")
    print("        属于数据迁移，不在本脚本职责内。先看清数字再决定。")


def main() -> int:
    ap = argparse.ArgumentParser(description="清理无人引用的抓拍帧")
    ap.add_argument("--db", default=str(ROOT / "data" / "fallcare.db"))
    ap.add_argument("--dir", default=str(ROOT / "data" / "thumbs"))
    ap.add_argument("--keep-days", type=int, default=30,
                    help="只清理早于 N 天的文件（默认 30；填 0 表示不设期限）")
    ap.add_argument("--apply", action="store_true", help="真删；不加只统计")
    ap.add_argument("--analyze-window", action="store_true",
                    help="额外输出「按回放窗口重裁」的收益上限（只读）")
    a = ap.parse_args()

    d = Path(a.dir)
    if not d.exists():
        print("目录不存在：%s" % d)
        return 1

    keep = referenced_names(Path(a.db))
    cutoff = time.time() - a.keep_days * 86400

    total = 0
    kept_ref = 0
    kept_new = 0
    victims = []
    for p in d.iterdir():
        if not p.is_file():
            continue
        total += 1
        if p.name in keep:
            kept_ref += 1
            continue
        try:
            if p.stat().st_mtime >= cutoff:
                kept_new += 1
                continue
        except OSError:
            continue
        victims.append(p)

    size = 0
    for v in victims:
        try:
            size += v.stat().st_size
        except OSError:
            pass

    print("目录文件总数      : %d" % total)
    print("  被事件引用(保留): %d" % kept_ref)
    print("  未到期(保留)    : %d" % kept_new)
    print("  可清理          : %d 个 / %.1f MB" % (len(victims), size / 1048576.0))

    if not victims and kept_new:
        print()
        print("提示：有 %d 个孤儿被 --keep-days %d 挡住了（都还没到期）。"
              % (kept_new, a.keep_days))
        print("      想看全量用 --keep-days 0。")

    if not a.apply:
        print()
        print("[dry-run] 加 --apply 才会真删。前 10 个样例：")
        for v in victims[:10]:
            print("  %s" % v.name)
        if a.analyze_window:
            analyze_window(Path(a.db), d)
        return 0

    ok = 0
    for v in victims:
        try:
            v.unlink()
            ok += 1
        except OSError as e:
            print("  删除失败 %s: %s" % (v.name, e))
    print()
    print("已删除 %d / %d 个文件" % (ok, len(victims)))
    return 0 if ok == len(victims) else 2


if __name__ == "__main__":
    raise SystemExit(main())
