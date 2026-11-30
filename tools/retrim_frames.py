# -*- coding: utf-8 -*-
"""按当前生产窗口重裁历史钉帧（A5）。

为什么需要这个脚本
------------------
2026-11-16 之前，camera.capture_event() 无条件取环形缓冲的「事件前 40 秒」，
于是那批事件钉了 69 485 帧、占 1.1 GB。11-16 改成按 stage 分档
（confirmed/suspected 前 3 秒、uncertain 前 6 秒，之后 3 秒）后，11-17 的
13 条新数据实测跨度中位 8.1 秒 —— 说明改动生效了，但历史帧没跟着改。

本脚本把历史帧按同一窗口重裁：更新 frames_json / frames_ts，并把不再被
任何事件引用的图片移入回收目录。

为什么删除判据必须是「全局引用集合」
------------------------------------
相邻事件的钉帧窗口会重叠。一条事件裁掉的帧，很可能正是另一条事件回放要的。
所以不能「这条事件不引用了就删」，只能「所有事件都不引用了才删」。

安全设计
--------
1. 默认 dry-run，不碰任何东西。要真改必须显式 --apply。
2. --apply 前强制检查数据库快照存在（VACUUM INTO 产物）。
3. 文件不删，移到 data/_trash_retrim_<stamp>/，验证回放无误后再 --purge。
4. frames_json 与 frames_ts 同事务更新，长度必须始终一致。
5. thumb_path 永不参与裁剪。
6. 窗口内一帧不剩的事件整条跳过，绝不制造空回放。

用法
----
    python -u tools/retrim_frames.py                # 只出报告
    python -u tools/retrim_frames.py --apply        # 改库 + 移文件到回收目录
    python -u tools/retrim_frames.py --purge        # 删回收目录（不可逆）
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "fallcare.db"
THUMBS = ROOT / "data" / "thumbs"

# 与 server/camera.py:435 的 before_s 分档保持一字不差
WINDOW_BEFORE = {"confirmed": 3.0, "suspected": 3.0, "uncertain": 6.0}
DEFAULT_BEFORE = 6.0
WINDOW_AFTER = 3.0
# 给心跳延迟留的余量，与 camera.py 里 onset 判定减 0.5 秒同源
MARGIN = 0.5


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024:
            return "%.1f %s" % (n, unit)
        n /= 1024.0
    return "%.1f TB" % n


def basename(p) -> str:
    return Path(str(p).replace("\\", "/")).name


def plan(conn: sqlite3.Connection) -> dict:
    """算出所有改动，但不落任何东西。"""
    rows = conn.execute(
        "SELECT id, type, stage, frames_json, frames_ts, thumb_path FROM events "
        "WHERE frames_json IS NOT NULL AND frames_json != '' AND frames_json != '[]' "
        "ORDER BY id"
    ).fetchall()

    updates = []            # (eid, new_frames_json, new_frames_ts)
    old_refs, new_refs = set(), set()
    thumb_keep = set()
    skipped = []            # (eid, reason)
    n_scan = 0
    before_total = after_total = 0
    n_trimmed = 0

    for r in rows:
        eid = r["id"]
        stage = str(r["stage"] or "").lower()
        if r["thumb_path"]:
            thumb_keep.add(basename(r["thumb_path"]))
        try:
            names = json.loads(r["frames_json"] or "[]")
            ts = json.loads(r["frames_ts"] or "[]")
        except Exception as e:                                   # noqa: BLE001
            skipped.append((eid, "frames 解析失败：%s" % e))
            continue
        if not isinstance(names, list) or not names:
            continue

        n_scan += 1
        for n in names:
            old_refs.add(basename(n))

        # frames_ts 缺失或与 frames_json 不等长 —— 无法判断每帧时间，
        # 原样保留，绝不猜。
        if not isinstance(ts, list) or not ts or len(ts) != len(names):
            skipped.append((eid, "frames_ts 缺失或长度不符（ts=%d / names=%d）"
                            % (len(ts) if isinstance(ts, list) else -1, len(names))))
            for n in names:
                new_refs.add(basename(n))
            before_total += len(names)
            after_total += len(names)
            continue

        before = WINDOW_BEFORE.get(stage, DEFAULT_BEFORE)
        lo, hi = -before - MARGIN, WINDOW_AFTER + MARGIN
        keep = [i for i, t in enumerate(ts)
                if isinstance(t, (int, float)) and lo <= t <= hi]
        before_total += len(names)

        # 一帧不剩 = 这条事件的钉帧时间戳与 stage 对不上，多半是更早的实验数据。
        # 整条跳过，不制造空回放。
        if not keep:
            numeric = [t for t in ts if isinstance(t, (int, float))]
            rng = "%.1f~%.1f" % (min(numeric), max(numeric)) if numeric else "无有效值"
            skipped.append((eid, "窗口[%.1f,%.1f]内 0 帧（实际 %s），整条跳过"
                            % (lo, hi, rng)))
            for n in names:
                new_refs.add(basename(n))
            after_total += len(names)
            continue

        new_names = [names[i] for i in keep]
        if len(new_names) < len(names):
            n_trimmed += 1
            updates.append((eid,
                            json.dumps(new_names, ensure_ascii=False),
                            json.dumps([ts[i] for i in keep])))
        for n in new_names:
            new_refs.add(basename(n))
        after_total += len(new_names)

    disk = {p.name for p in THUMBS.iterdir() if p.is_file()} if THUMBS.is_dir() else set()
    # 保留集 = 新引用 ∪ 所有 thumb
    survivors = new_refs | thumb_keep
    removable = disk - survivors
    # 区分「本次裁掉的」与「本来就没人引用的」
    cut_by_me = removable & old_refs
    already_orphan = removable - old_refs

    def total_bytes(names):
        s = 0
        for n in names:
            try:
                s += (THUMBS / n).stat().st_size
            except OSError:
                pass
        return s

    return {
        "updates": updates,
        "skipped": skipped,
        "n_scan": n_scan,
        "n_trimmed": n_trimmed,
        "before_total": before_total,
        "after_total": after_total,
        "disk": len(disk),
        "survivors": len(survivors & disk),
        "missing_refs": len(new_refs - disk),
        "cut_by_me": cut_by_me,
        "already_orphan": already_orphan,
        "cut_bytes": total_bytes(cut_by_me),
        "orphan_bytes": total_bytes(already_orphan),
    }


def report(p: dict) -> None:
    print("=" * 68)
    print("重裁计划（未改动任何东西）")
    print("=" * 68)
    print("扫描有帧事件        : %d 条" % p["n_scan"])
    print("需要裁剪            : %d 条" % p["n_trimmed"])
    print("帧数                : %d → %d（少 %d 帧，%.1f%%）"
          % (p["before_total"], p["after_total"],
             p["before_total"] - p["after_total"],
             100.0 * (p["before_total"] - p["after_total"]) / max(1, p["before_total"])))
    print()
    print("磁盘图片            : %d 个" % p["disk"])
    print("裁后仍被引用        : %d 个" % p["survivors"])
    print("  本次裁剪产生孤儿  : %d 个 / %s" % (len(p["cut_by_me"]), human(p["cut_bytes"])))
    print("  历史遗留孤儿      : %d 个 / %s" % (len(p["already_orphan"]), human(p["orphan_bytes"])))
    print("库里有、磁盘没有    : %d 个 %s"
          % (p["missing_refs"], "（回放会 404，需人工核查）" if p["missing_refs"] else ""))
    print()
    if p["skipped"]:
        print("跳过 %d 条：" % len(p["skipped"]))
        from collections import Counter
        c = Counter(reason.split("（")[0].split("，")[0] for _, reason in p["skipped"])
        for k, v in c.most_common():
            print("  - %-40s %d 条" % (k[:40], v))
        for eid, reason in p["skipped"][:5]:
            print("    样例 ev%s：%s" % (eid, reason))
        print()


def snapshot_ok() -> tuple[bool, str]:
    cands = sorted((ROOT / "data").glob("fallcare_backup_*.db"),
                   key=lambda x: x.stat().st_mtime, reverse=True)
    if not cands:
        return False, "找不到 data/fallcare_backup_*.db"
    newest = cands[0]
    age_h = (time.time() - newest.stat().st_mtime) / 3600.0
    return True, "%s（%.1f 小时前，%.1f MB）" % (
        newest.name, age_h, newest.stat().st_size / 1048576.0)


def apply_plan(conn: sqlite3.Connection, p: dict, trash: Path) -> None:
    ok, msg = snapshot_ok()
    if not ok:
        print("拒绝执行：%s" % msg)
        print("先做快照：python -c \"import sqlite3;"
              "sqlite3.connect('data/fallcare.db')"
              ".execute(\\\"VACUUM INTO 'data/fallcare_backup_<stamp>.db'\\\")\"")
        sys.exit(2)
    print("库快照：%s" % msg)

    # 先落库，再移文件。反过来一旦事务失败，库会指向不存在的文件 → 回放 404。
    # 这个顺序错了只能靠快照恢复。
    try:
        conn.execute("BEGIN IMMEDIATE")
        for eid, fj, ft in p["updates"]:
            cur = conn.execute(
                "UPDATE events SET frames_json=?, frames_ts=? WHERE id=?",
                (fj, ft, eid))
            if cur.rowcount != 1:
                raise RuntimeError("更新 ev%s 影响行数 %d" % (eid, cur.rowcount))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    print("已更新 %d 条事件的 frames_json / frames_ts" % len(p["updates"]))

    trash.mkdir(parents=True, exist_ok=True)
    moved = failed = 0
    targets = sorted(p["cut_by_me"] | p["already_orphan"])
    for i, n in enumerate(targets, 1):
        src, dst = THUMBS / n, trash / n
        try:
            if dst.exists():
                dst = trash / ("dup_%d_%s" % (i, n))
            os.replace(src, dst)
            moved += 1
        except OSError as e:                                       # noqa: BLE001
            failed += 1
            if failed <= 5:
                print("  移动失败 %s：%s" % (n, e))
        if i % 5000 == 0:
            print("  ... 已移动 %d / %d" % (i, len(targets)))
    print("已移入回收目录 %d 个，失败 %d 个" % (moved, failed))
    print("回收目录：%s" % trash)
    print()
    print("下一步：抽 3 条历史 L2 告警，打开 /static/replay.html 确认能播。")
    print("确认无误后执行：python -u tools/retrim_frames.py --purge")


def purge() -> None:
    dirs = sorted((ROOT / "data").glob("_trash_retrim_*"))
    if not dirs:
        print("没有回收目录")
        return
    for d in dirs:
        n = sum(1 for _ in d.iterdir()) if d.is_dir() else 0
        sz = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        shutil.rmtree(d)
        print("已删除 %s（%d 个文件 / %s）" % (d.name, n, human(sz)))


def main() -> None:
    ap = argparse.ArgumentParser(description="按生产窗口重裁历史钉帧")
    ap.add_argument("--apply", action="store_true", help="真执行（改库 + 移文件）")
    ap.add_argument("--purge", action="store_true", help="删除回收目录，不可逆")
    ap.add_argument("--stamp", default=time.strftime("%Y%m%d_%H%M%S"))
    args = ap.parse_args()

    if args.purge:
        purge()
        return

    if not DB_PATH.exists():
        print("找不到数据库：%s" % DB_PATH)
        sys.exit(2)

    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        p = plan(conn)
        report(p)
        if not args.apply:
            print("这是 dry-run。要执行加 --apply。")
            return
        if not p["updates"]:
            print("没有需要裁剪的事件。")
            return
        apply_plan(conn, p, ROOT / "data" / ("_trash_retrim_%s" % args.stamp))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
