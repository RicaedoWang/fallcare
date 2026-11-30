#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""watch_fall.py —— 真摔倒测试的实时监控，盯端侧姿态状态跃迁 + 后端新事件/告警。

用法：
    python tools/watch_fall.py --dur 120 --base 50

职责（只读，不写任何东西）：
  1. 每 0.5s 抓 /api/health 的 posture（st/code/score/trunk/wh/unc），
     只在「状态发生跃迁」时打印一行，避免刷屏。
  2. 每 2s 抓 /api/events，发现新事件（id > base）立即打印。
  3. 每 2s 抓 /api/alerts，发现新告警立即打印。

关键：stdout 用 flush=True 强制行输出，避免后台管道块缓冲导致看不到实时输出。
"""
import argparse
import json
import sys
import time
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)

BASE = "http://127.0.0.1:8787"
ST = {0: "正常", 1: "疑似", 2: "确认"}


def log(msg):
    print(msg, flush=True)


def get(path):
    try:
        with urllib.request.urlopen(BASE + path, timeout=3) as r:
            return json.load(r)
    except Exception as e:
        return {"_err": str(e)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dur", type=float, default=180)
    ap.add_argument("--base", type=int, default=0, help="事件 id 基线，只报比它大的")
    a = ap.parse_args()

    t0 = time.time()
    last_key = None
    seen_ev = set()
    seen_alert = set()
    last_ev_poll = 0.0
    last_al_poll = 0.0

    log("[watch] 开始监控 dur=%.0fs base=%d" % (a.dur, a.base))

    while time.time() - t0 < a.dur:
        h = get("/api/health")
        if "_err" in h:
            time.sleep(0.5)
            continue
        cam = h.get("serial", {}).get("camera", {})
        p = cam.get("posture", {})
        st = p.get("st", -9)
        code = p.get("code", "")
        score = p.get("score", 0)
        trunk = p.get("trunk", -1)
        wh = p.get("wh", 0)
        unc = p.get("unc", "")
        unc_n = p.get("unc_n", 0)
        seq = p.get("seq", 0)
        key = (st, code, unc)

        if key != last_key:
            el = time.time() - t0
            log("[%6.1fs] ST=%s(%s) score=%.2f trunk=%s wh=%.2f unc=%s/%d seq=%d"
                % (el, st, ST.get(st, "?"), score,
                   ("%.0f" % trunk) if trunk is not None and trunk >= 0 else "-",
                   wh, unc or "-", unc_n, seq))
            last_key = key

        # 事件每 2s 查一次
        now = time.time()
        if now - last_ev_poll >= 2.0:
            last_ev_poll = now
            ev = get("/api/events")
            if "_err" not in ev:
                rows = ev if isinstance(ev, list) else ev.get("events", ev.get("items", []))
                for r in rows:
                    if not isinstance(r, dict):
                        continue
                    eid = r.get("id", 0)
                    if eid <= a.base or eid in seen_ev:
                        continue
                    seen_ev.add(eid)
                    log("[%6.1fs] ★新事件 #%d type=%s sev=%s"
                        % (time.time() - t0, eid, r.get("type"), r.get("severity")))

        # 告警每 2s 查一次
        if now - last_al_poll >= 2.0:
            last_al_poll = now
            al = get("/api/alerts")
            if isinstance(al, dict) and "_err" not in al:
                rows = al.get("alerts", al.get("items", []))
                if isinstance(rows, list):
                    for r in rows:
                        if not isinstance(r, dict):
                            continue
                        aid = r.get("id")
                        if aid in seen_alert:
                            continue
                        seen_alert.add(aid)
                        log("[%6.1fs] ★新告警 #%s lvl=%s ev=%s rule=%s"
                            % (time.time() - t0, aid, r.get("level"),
                               r.get("event_id"), r.get("rule_id")))

        time.sleep(0.5)

    log("[watch] 结束")


if __name__ == "__main__":
    main()
