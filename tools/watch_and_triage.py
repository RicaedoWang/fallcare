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
    python -m tools.watch_and_triage            # 持续轮询（默认开云端复核）
    python -m tools.watch_and_triage --once     # 只补一轮就退出
    python -m tools.watch_and_triage --no-llm   # 逃生开关：只跑规则，不调模型

2026-12-01（C2 实测后改默认）：
    原来默认 use_llm=False，注释写着「演示别开」。后果不是"慢一点"，是
    **B 批次整条云端兜底链路在生产上一次都没跑过**——C2 那 21 分钟里
    Agent 一次没被调用、context_signals 整表为空、35 条 L2 全是规则裸判。
    端侧检测 + 云端兜底是这个项目的核心分工，默认关掉等于只有一半。

    但不能对所有事件开：C2 实测 193 条 / 21 分钟 ≈ 9.2 条/分钟，
    单条 triage 调模型 6~10 秒，串行吞吐约 8 条/分钟 → 队列必然积压。
    所以只在 stage=confirmed 调模型（C2 里 76 条 / 21 分钟 ≈ 3.6 条/分钟，
    余量 2 倍以上）；suspected/uncertain 本来就被封顶 L1，
    让规则毫秒级处理完，既省时间又省钱。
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


def pending(conn, limit=5, since_ms=None,
            settle_ms=5000, fast_score=agent.FAST_L2_SCORE):
    """还没有告警的事件。alerts.event_id 上没有就说明没人处置过。

    settle_ms（2026-12-01 23:25 加）：**等抓拍图落盘再处置**。
    实测：端侧发完 EVT 之后，13 帧抓拍图还要经串口传约 3 秒。守护进程 2 秒轮询，
    事件一入库就去 triage，此时磁盘上只有 0~2 帧——
      - _auto_review 读不到帧，返回 None，**verdict 一条都没写**
      - Agent 的 inspect_image 也读不到，只能写"画面缺失，需人工核实"
    23:23 的真实事件 ev2141 就是这样：现场 L2、无复核、无信号；
    十分钟后拿同一条复跑，复核立刻给出 not_fall 0.9 / visible=full / L1。
    所以中间档 confirmed 必须等图片齐了再处理。

    高分 confirmed（score≥0.55）走快通道，不需要图，放行不等待——
    真摔的每一秒都不能用来等 JPEG。

    since_ms：只补最近 N 分钟的事件。
    实测教训：C2 那一轮停机 + llm=False，攒下 186 条未处置（86 条 confirmed）。
    重启后如果全量补跑，会拿模型重算两小时前的旧事件——既烧钱，又会让家属
    列表里突然冒出一堆过去时告警。旧事件留在库里不动（那是历史，不是漏报），
    但绝不能再进处置队列。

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
        """SELECT e.id, e.seq, e.type, e.stage, e.score, e.trunk_deg,
                  e.upright_ago_ms, e.track
             FROM events e
             LEFT JOIN alerts a ON a.event_id = e.id
            WHERE a.id IS NULL AND e.type IN ('fall', 'still', 'bed_exit')
              AND (? IS NULL OR e.received_at >= ?)
              AND (e.received_at <= ? OR (e.stage = 'confirmed' AND e.score >= ?))
            ORDER BY
                CASE
                    WHEN e.stage='confirmed' AND e.trunk_deg IS NOT NULL
                         AND e.trunk_deg >= 45 THEN 0
                    WHEN e.stage='confirmed' THEN 1
                    -- 过渡态（疑似但实测横躺）排在普通 suspected 之前：
                    -- 它可能是真摔，只是差 0.01 分没到 confirmed
                    WHEN e.stage='suspected' AND e.trunk_deg IS NOT NULL
                         AND e.trunk_deg >= 45 THEN 2
                    WHEN e.stage='suspected' THEN 3
                    ELSE 4
                END ASC,
                e.id ASC""",
        (since_ms, since_ms, db.now_ms() - int(settle_ms or 0), float(fast_score)),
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


def recently_alerted(conn, track, window_s: float) -> bool:
    """同一轨道在合并窗口内已经处置过 → 这条事件反正会被合并，不必再花模型时间。

    为什么需要（2026-12-01 落地）：C2 实测躺沙发 21 分钟产生 76 条 confirmed。
    每条都调模型（复核 3s + Agent 8s ≈ 11s），串行要 14 分钟才追完，
    队列一积压，后面真摔的事件就得排在几十条误报后面——
    "云端兜底"反而把"必须快"的那条拖慢了。
    5 分钟内同 track 已有告警说明这条注定并进那条，规则定级足够。
    """
    if track is None:
        return False
    row = conn.execute(
        "SELECT 1 FROM alerts a JOIN events e ON e.id = a.event_id "
        "WHERE e.track = ? AND a.level > 0 AND a.created_at >= ? LIMIT 1",
        (track, db.now_ms() - int(window_s * 1000))).fetchone()
    return bool(row)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="只补一轮")
    ap.add_argument("--no-llm", action="store_true",
                    help="只跑规则，不调模型（排障/断网时用）")
    ap.add_argument("--llm", action="store_true", help="兼容旧调用；现在默认就开")
    ap.add_argument("--interval", type=float, default=POLL_S)
    ap.add_argument("--max-age-min", type=float, default=30,
                    help="只补最近 N 分钟的事件（默认 30；旧事件留在库里不重跑）")
    args = ap.parse_args()

    use_llm = not args.no_llm
    cfg = config.load()
    cfg.ensure_dirs()
    conn = db.open_db(cfg.db_path)

    print("[triage-watch] db=%s llm=%s interval=%.1fs 只看最近 %s 分钟"
          % (cfg.db_path, use_llm, args.interval, args.max_age_min))
    since_ms = (db.now_ms() - int(args.max_age_min * 60000)
                if args.max_age_min and args.max_age_min > 0 else None)
    n_total = 0
    while True:
        try:
            rows = pending(conn, since_ms=since_ms)
        except Exception as e:
            print("[!] 查询失败 %s: %s" % (type(e).__name__, e))
            rows = []

        for r in rows:
            eid = r["id"]
            # 两个口子才花模型时间：
            #   confirmed  —— 主链路，两层检测的第二次
            #   过渡态     —— 端侧只肯给 suspected，但实测 trunk≥45° 且 2 秒内还直立过
            #                 （2026-12-01 夜 A 测试 ev2160：920ms 前站着、现在躯干 90°，
            #                   score 0.340 差 0.01 到阈值，端侧不确认 → 真摔只发 L1）
            # uncertain 与普通 suspected 不开：它们封顶 L1，且 C2 实测 193 条 / 21 分钟，
            # 逐条问模型队列追不上端侧。
            transition = agent.is_cloud_transition(r)
            want_llm = use_llm and (str(r["stage"] or "").lower() == "confirmed"
                                    or transition)
            why_rule = ""
            # 吞吐闸：同 track 合并窗口内已处置过，就不重复问模型（C2：躺一次 76 条）。
            # 过渡态豁免——"前面一条误报、紧接着真摔"是最糟的组合，
            # 被误报挡掉等于漏报。它足够罕见（全库 3 条），不值得省这 8 秒。
            if want_llm and not transition and recently_alerted(
                    conn, r["track"], float(cfg.merge_window_s or 300)):
                want_llm = False
                why_rule = " 合并窗口内已处置"
            t0 = time.time()
            try:
                res = agent.triage_event(conn, cfg, eid,
                                         use_llm=want_llm, persist=True)
            except Exception as e:
                print("[!] #%d triage 失败 %s: %s" % (eid, type(e).__name__, e))
                continue
            ms = (time.time() - t0) * 1000
            if res.get("ok"):
                n_total += 1
                extra = ""
                if res.get("context_verified", {}).get("signals"):
                    extra += " 信号=%s" % [
                        s.get("signal") for s in res["context_verified"]["signals"]]
                if res.get("merged_into"):
                    extra += " 合并进#%s" % res["merged_into"]
                print("[+] #%d seq=%s %s/%s score=%s -> L%s %s %s (%.0fms%s%s)"
                      % (eid, r["seq"], r["type"], r["stage"], r["score"],
                         res.get("level"), res.get("rule_id"),
                         res.get("mode"), ms,
                         " llm" if want_llm else " rule", why_rule))
                if extra:
                    print("    " + extra.strip())
            else:
                print("[!] #%d 未处置：%s" % (eid, res.get("error")))

        if args.once:
            break
        time.sleep(args.interval)

    print("[triage-watch] 本轮累计处置 %d 条" % n_total)


if __name__ == "__main__":
    main()
