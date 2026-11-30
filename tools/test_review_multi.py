#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实测多帧视觉复核：拿真实钉帧调一次 deepseek-flash，看结论和耗时。

用法：
    python tools/test_review_multi.py [event_id]

为什么单独写脚本而不是直接打 API：先确认「多图 + 文字交错」这种 messages
结构模型能吃下去，再谈接进业务流。不然接口 500 了还得先分辨是格式问题还是逻辑问题。
"""
import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import config, db, review  # noqa: E402


def main():
    eid = int(sys.argv[1]) if len(sys.argv) > 1 else 539
    cfg = config.load()
    conn = db.open_db(cfg.data_dir / "fallcare.db")
    r = conn.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
    if r is None:
        print("事件 %s 不存在" % eid)
        return 1

    names = json.loads(r["frames_json"] or "[]")
    ts_raw = r["frames_ts"] if "frames_ts" in r.keys() else None
    ts = json.loads(ts_raw or "[]")
    if len(ts) != len(names):
        n = len(names)
        ts = [-2.0 + 4.0 * i / (n - 1) if n > 1 else 0.0 for i in range(n)]
        print("[注] 该事件没有真实帧时间戳，按 4 秒窗口等间隔近似")

    print("事件 %s: stage=%s score=%s 钉帧 %d 张" % (eid, r["stage"], r["score"], len(names)))

    items = []
    for t, nm in sorted(zip(ts, names), key=lambda x: x[0]):
        p = cfg.thumbs_dir / Path(nm).name
        if p.exists():
            items.append((float(t), p.read_bytes()))
    print("可用帧 %d 张，送审前抽 %d 张" % (len(items), min(len(items), review.MAX_FRAMES)))
    if not items:
        print("没有可用帧")
        return 1

    ctx = {
        "type": r["type"], "stage": r["stage"], "score": r["score"],
        "p_fall": r["p_fall"], "trunk_deg": r["trunk_deg"],
        "head_below_hip": r["head_below_hip"],
    }
    print("端侧判据:", json.dumps(ctx, ensure_ascii=False))

    res = review.review_frames(items, ctx=ctx, cfg=cfg)
    print("\n--- 模型结论 ---")
    for k in ("verdict", "trajectory", "confidence", "reason", "frames_used",
              "frame_ts", "latency_ms", "tokens", "error"):
        if k in res:
            print("%-12s %s" % (k, res[k]))
    print("\n原始输出:", (res.get("raw") or "")[:300])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
