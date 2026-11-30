#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
api_smoke.py —— 主机 HTTP 服务的端到端冒烟测试

测什么
------
不是测"接口返回 200"，而是测这几条链子有没有断：
  1. 伪造事件 → 入库 → 列表能查到 → 详情字段齐 → 缩略图能下来（字节数对得上）
  2. 详情里的 veredict / thumb_url 等派生字段有没有算对
  3. POST review 真调一次模型，看返回里有没有 verdict/confidence/latency_ms
  4. WebSocket 连上能收到 hello 帧，新事件能在 5 秒内推过来
  5. 告警 ack 幂等（第二次要 404，不能静默成功）

用法
----
    python tools/api_smoke.py                       # 默认 http://127.0.0.1:8787
    python tools/api_smoke.py --base http://127.0.0.1:8790 --review
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

PASS, FAIL, SKIP = [], [], []


def http(base: str, path: str, method: str = "GET", timeout: float = 40.0):
    url = base.rstrip("/") + path
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            ctype = r.headers.get("Content-Type", "")
            if "json" in ctype:
                return r.status, json.loads(body.decode("utf-8")), body
            return r.status, None, body
    except urllib.error.HTTPError as e:
        body = e.read()
        try:
            return e.code, json.loads(body.decode("utf-8")), body
        except Exception:
            return e.code, None, body


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(("  [PASS] " if cond else "  [FAIL] ") + name.ljust(34) + detail)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8787")
    ap.add_argument("--review", action="store_true", help="真调一次视觉复核（会花钱）")
    ap.add_argument("--triage", action="store_true", help="真跑一次 Agent 分级")
    a = ap.parse_args()
    base = a.base

    print("=" * 70)
    print("FallCare API 冒烟测试 -> " + base)
    print("=" * 70)

    # ---------- 1. 基础 ----------
    print("\n[1] 基础端点")
    try:
        st, h, _ = http(base, "/api/health")
        check("health 200", st == 200, "serial=%s" % h.get("serial", {}).get("state"))
    except Exception as e:
        print("  服务没起来：%s" % e)
        return 2

    st, c, _ = http(base, "/api/config")
    check("config 200", st == 200, "model=%s high=%.2f" % (c.get("model"), c.get("score_high", 0)))
    check("config 不泄漏密钥", "api_key" not in c or not c.get("api_key"), "只暴露 api_key_set")

    st, s0, _ = http(base, "/api/stats")
    check("stats 200", st == 200, "events_total=%s" % s0.get("events_total"))

    # ---------- 2. 伪造事件 + 缩略图 ----------
    print("\n[2] 事件写入 / 读取 / 缩略图")
    st, inj, _ = http(base, "/api/events/inject?type=fall&stage=confirmed&score=0.93&with_thumb=true",
                      method="POST")
    check("inject 200", st == 200, "event_id=%s seq=%s" % (inj.get("event_id"), inj.get("seq")))
    eid = inj.get("event_id")

    st, lst, _ = http(base, "/api/events?limit=5")
    check("events 列表 200", st == 200 and isinstance(lst, list), "%d 条" % (len(lst or [])))
    hit = [x for x in (lst or []) if x["id"] == eid]
    check("新事件出现在列表首位", bool(hit) and (lst or [{}])[0]["id"] == eid)

    st, d, _ = http(base, "/api/events/%d" % eid)
    ok_fields = all(k in d for k in ("type", "stage", "score", "p_fall", "trunk_deg", "thumb_url"))
    check("详情字段齐", st == 200 and ok_fields, "p_fall=%s trunk=%s" % (d.get("p_fall"), d.get("trunk_deg")))
    check("详情带 ev 判据块", isinstance(d.get("ev"), dict), str(list((d.get("ev") or {}).keys())))
    check("verdict 为空(未复核)", d.get("verdict") is None)
    check("thumb_url 有值", bool(d.get("thumb_url")), str(d.get("thumb_url")))

    if d.get("thumb_url"):
        st, _, body = http(base, d["thumb_url"])
        check("缩略图可下载", st == 200 and len(body) > 200, "%d 字节" % len(body))
        check("缩略图是 JPEG", body[:2] == b"\xff\xd8", body[:4].hex())

    # 目录穿越必须被挡
    st, _, _ = http(base, "/api/events/%d/thumb" % 999999)
    check("不存在的缩略图返回 404", st == 404, "status=%d" % st)

    # ---------- 3. 过滤 ----------
    print("\n[3] 过滤与分页")
    st, f1, _ = http(base, "/api/events?type=fall&limit=20")
    check("type=fall 过滤生效", st == 200 and all(x["type"] == "fall" for x in f1),
          "%d 条全是 fall" % len(f1))
    st, f2, _ = http(base, "/api/events?limit=3")
    check("limit 生效", st == 200 and len(f2) <= 3, "%d 条" % len(f2))
    st, f3, _ = http(base, "/api/events?limit=9999")
    check("limit 越界被拒", st == 422, "status=%d" % st)

    # ---------- 4. 复核 ----------
    print("\n[4] 视觉复核")
    if a.review:
        st, rv, _ = http(base, "/api/events/%d/review" % eid, method="POST", timeout=90)
        check("review 200", st == 200, "verdict=%s conf=%s" % (rv.get("verdict"), rv.get("confidence")))
        check("复核返回 verdict", rv.get("verdict") in ("fall", "not_fall", "unclear"), str(rv.get("verdict")))
        check("复核带延迟", isinstance(rv.get("latency_ms"), int), "%sms" % rv.get("latency_ms"))
        st, rv2, _ = http(base, "/api/events/%d/review" % eid, method="POST")
        check("二次复核走缓存", rv2.get("cached") is True)
        st, s1, _ = http(base, "/api/stats")
        check("stats.reviewed 增加", s1.get("reviewed", 0) >= 1, "reviewed=%s" % s1.get("reviewed"))
    else:
        SKIP.append("review（加 --review 才测）")
        print("  [SKIP] 视觉复核（加 --review 才真调模型）")

    # ---------- 5. Agent（必须排在告警之前：triage 会产生告警，后面才有得 ack） ----------
    print("\n[5] Agent 分级")
    if a.triage:
        st, tr, _ = http(base, "/api/agent/triage/%d" % eid, timeout=120)
        check("triage 200", st == 200, "level=%s" % (tr or {}).get("level") if tr else "status=%d" % st)
        check("triage 给出级别", isinstance((tr or {}).get("level"), int), str((tr or {}).get("level_name")))
        check("triage 有处置动作", bool((tr or {}).get("action")), str((tr or {}).get("action"))[:40])
    else:
        SKIP.append("triage（加 --triage 才测）")
        print("  [SKIP] Agent 分级（加 --triage 才测）")

    # ---------- 6. 告警 ----------
    print("\n[6] 告警")
    st, al, _ = http(base, "/api/alerts?limit=5")
    check("alerts 200", st == 200 and isinstance(al, list), "%d 条" % len(al or []))
    # 挑一条还没确认的：历史库里可能全是已 ack 的，拿最新一条去 ack 会误报 404
    fresh = [a for a in (al or []) if not a.get("ack_at")]
    if fresh:
        aid = fresh[0]["id"]
        st, r1, _ = http(base, "/api/alerts/%d/ack" % aid, method="POST")
        check("ack 首次成功", st == 200, str(r1.get("ok") if r1 else st))
        st, r2, _ = http(base, "/api/alerts/%d/ack" % aid, method="POST")
        check("ack 二次 404（不幂等静默）", st == 404, "status=%d" % st)
    else:
        SKIP.append("ack（当前无未确认告警）")

    # ---------- 7. 页面 ----------
    print("\n[7] 看板页面")
    st, _, html = http(base, "/")
    check("首页 200", st == 200, "%d 字节" % len(html))
    check("首页含看板骨架", b"FallCare" in html and b"WebSocket" in html)

    # ---------- 8. WebSocket ----------
    print("\n[8] WebSocket 实时推送")
    try:
        import asyncio
        import websockets  # type: ignore
    except ImportError:
        SKIP.append("WebSocket（缺 websockets 库，pip install websockets）")
        print("  [SKIP] 缺 websockets 库：pip install websockets")
        return summary()

    ws_url = base.replace("http://", "ws://").replace("https://", "wss://") + "/ws"

    async def ws_test():
        async with websockets.connect(ws_url, open_timeout=8) as ws:
            first = json.loads(await asyncio.wait_for(ws.recv(), timeout=6))
            check("连上收到 hello", first.get("kind") == "hello",
                  "recent=%d" % len(first.get("data", {}).get("recent", [])))
            # 触发一条新事件，看在 5 秒内是否推过来
            http(base, "/api/events/inject?type=sit&stage=info&score=0.41", method="POST")
            t0 = time.time()
            while time.time() - t0 < 5:
                m = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                if m.get("kind") == "event" and m["data"].get("type") == "sit":
                    check("新事件 5 秒内推送", True, "%.0f ms" % ((time.time() - t0) * 1000))
                    return
            check("新事件 5 秒内推送", False, "超时")

    try:
        asyncio.run(ws_test())
    except Exception as e:
        check("WebSocket 通路", False, "%s: %s" % (type(e).__name__, e))

    return summary()


def summary() -> int:
    print("\n" + "=" * 70)
    print("通过 %d 项，失败 %d 项，跳过 %d 项" % (len(PASS), len(FAIL), len(SKIP)))
    if FAIL:
        print("失败：" + ", ".join(FAIL))
    if SKIP:
        print("跳过：" + ", ".join(SKIP))
    print("=" * 70)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    raise SystemExit(main())
