# -*- coding: utf-8 -*-
"""补偿器：把"已入库但还没有生成告警"的事件补上处置。

为什么需要它：
    端侧 EVT 经串口进 events 表之后，不会自动进入 triage 流程——那一环原本
    只挂在 `GET /api/agent/triage/{id}` 上，得有人去点。演示时总不能摔完了
    再手敲 curl。

为什么不直接改 serial_bridge：
    串口读取线程每秒要处理 4 帧图像 + 事件，在里面调 triage 会阻塞收帧；
    而且 triage 落告警时会触发 dispatch（短信/微信投递），那是有外部副作用
    的动作，不该塞进收包路径。所以拆成独立进程，只补数据，不动核心链路。

用法：
    python -m tools.watch_and_triage            # 持续轮询
    python -m tools.watch_and_triage --once     # 只补一轮就退出
    python -m tools.watch_and_triage --llm      # 允许调 LLM（慢，演示别开）

定级用 use_llm=False 的纯规则通道，毫秒级返回；LLM 复核留给人工或前端触发。
"""
import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from server import agent, config, db  # noqa: E402

POLL_S = 2.0


def pending(conn, limit=5):
    """还没有告警的事件。alerts.event_id 上没有就说明没人处置过。

    优先级插队（2026-11-16，真摔告警被积压队列挡住）：
    原来是 ORDER BY e.id ASC 的 FIFO，53 条 uncertain 噪音积压时，真摔
    （confirmed + 躯干实测横躺）排在队尾，要等几分钟才轮到，老人摔了等
    不起。改成按「危险程度」排序：
      0 级最优先 = confirmed 且 trunk_deg≥45°（端侧实测到人横躺，真摔铁证）
      1 级次之   = confirmed（端侧确认但没实测到横躺）
      2 级再次   = suspected（端侧只判疑似）
      3 级最末   = uncertain（端侧自己都看不清的噪音）
    同级内再按 id 升序（老的先处理，保持 FIFO 稳定性）。

    BUG-060（2026-11-16 实测）：判"处置过没有"只看 alerts.event_id 是不够的。
    同类合并会把事件 id 收进 merged_events，但 event_id 只指向其中最新那条；
    剩下几条事件在 alerts 表里查不到自己的 id，于是被当成"没人管过"反复重跑
    ——实测 ev1239 因此被 triage 两次，第二次还新建了一条重复告警 908，
    白烧一轮 LLM（每轮 1~3 秒、上千 token）。所以这里把 merged_events 里
    出现过的事件也一并算作已处置。
    """
    rows = conn.execute(
        """SELECT e.id, e.seq, e.type, e.stage, e.score, e.trunk_deg
             FROM events e
             LEFT JOIN alerts a ON a.event_id = e.id
            WHERE a.id IS NULL AND e.type IN ('fall', 'still', 'bed_exit')
            ORDER BY
                CASE
                    WHEN e.stage='confirmed' AND e.trunk_deg IS NOT NULL
                         AND e.trunk_deg >= 45 THEN 0
                    WHEN e.stage='confirmed' THEN 1
                    WHEN e.stage='suspected' THEN 2
                    ELSE 3
                END ASC,
                e.id ASC""",
    ).fetchall()

    # 已被合并进某条告警的事件，不再重复处置。SQL 里拿 JSON 数组没法干净地
    # 精确匹配（LIKE '%1239%' 会把 11239 也算命中），所以在 Python 侧解析。
    merged_ids = set()
    for (mj,) in conn.execute(
            "SELECT merged_events FROM alerts WHERE merged_events IS NOT NULL"):
        try:
            for x in json.loads(mj):
                merged_ids.add(int(x))
        except Exception:
            continue

    out = [r for r in rows if int(r[0]) not in merged_ids]
    return out[:limit]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="只补一轮")
    ap.add_argument("--llm", action="store_true", help="允许调用 LLM 复核（慢）")
    ap.add_argument("--interval", type=float, default=POLL_S)
    args = ap.parse_args()

    cfg = config.load()
    cfg.ensure_dirs()
    conn = db.open_db(cfg.db_path)

    print("[triage-watch] db=%s llm=%s interval=%.1fs"
          % (cfg.db_path, args.llm, args.interval))
    n_total = 0
    while True:
        try:
            rows = pending(conn)
        except Exception as e:
            print("[!] 查询失败 %s: %s" % (type(e).__name__, e))
            rows = []

        for r in rows:
            eid = r["id"]
            t0 = time.time()
            try:
                res = agent.triage_event(conn, cfg, eid,
                                         use_llm=args.llm, persist=True)
            except Exception as e:
                print("[!] #%d triage 失败 %s: %s" % (eid, type(e).__name__, e))
                continue
            ms = (time.time() - t0) * 1000
            if res.get("ok"):
                n_total += 1
                print("[+] #%d seq=%s %s/%s score=%s -> L%s %s (%.0fms)"
                      % (eid, r["seq"], r["type"], r["stage"], r["score"],
                         res.get("level"), res.get("rule_id"), ms))
            else:
                print("[!] #%d 未处置：%s" % (eid, res.get("error")))

        if args.once:
            break
        time.sleep(args.interval)

    print("[triage-watch] 本轮累计处置 %d 条" % n_total)


if __name__ == "__main__":
    main()
