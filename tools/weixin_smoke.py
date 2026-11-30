#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
weixin_smoke.py —— T-819 微信 ClawBot 通道验收

为什么单独验
------------
微信通道和 webhook 的性质完全不同：webhook 是本机 HTTP，几毫秒就回；
微信这条要经 OpenClaw 进程 → gateway → 微信服务端，实测 8~9 秒。
用同一套超时和同一套断言去套它，只会得到"偶发失败"这种没法定位的结论。
所以单独验，把延迟、失败原因、状态流转都打成数字。

验五条，每条都要有可观察证据，不许"没报错就算过"：

  A. 通道已注册：notify.CHANNELS 里有 weixin，且能定位到 openclaw 入口
  B. 端到端两路：注入 L2 跌倒 → deliveries 同时出现 weixin 与 webhook，都 sent
  C. 失败可诊断：target 非法 → status=failed 且 error 说得出原因，alerts 照常落库
  D. 入口缺失可诊断：openclaw 路径指错 → 报"未找到"，不抛异常
  E. 超时留够：weixin_timeout_s 必须大于实测延迟，否则现场必炸

用法
----
    python -m server.api --port 8787 --no-serial      # 服务可以开着，本脚本自带连接
    python tools/webhook_sink.py --port 8899          # B 段需要收信器
    python tools/weixin_smoke.py
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from server import agent, config, db, dispatch, notify  # noqa: E402

RESULTS = []


def check(name: str, ok: bool, detail: str = ""):
    detail = "" if detail is None else str(detail)
    RESULTS.append((name, ok, detail))
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", name,
                          ("  — " + detail) if detail else ""), flush=True)


def make_event(conn, sid, *, score=0.96, stage="confirmed", track=7, typ="fall"):
    evt = {
        "seq": int(time.time() * 1000) % 10_000_000, "dev": "wxsmoke",
        "ts": db.now_ms(), "type": typ, "stage": stage,
        "score": score, "track": track, "thumb": 0,
        "ev": {"p_fall": score, "trunk_deg": 68.5, "leg_ext": 0.10, "frames": 20},
    }
    ok, eid = db.insert_event(conn, sid, evt, thumb_path=None, source="test")
    return eid


def wait_rows(conn, alert_id, want_channels, timeout=45.0):
    """等所有想看的通道都出现，返回 (是否齐, 实际行列表)。

    微信 8~9 秒 + webhook 毫秒级，串行投递所以最坏要等两条加起来。
    给定 45 秒是为了给 gateway 冷启动留余量，不是常态耗时。
    """
    t_end = time.time() + timeout
    rows = []
    while time.time() < t_end:
        rows = [dict(r) for r in db.deliveries_for_alert(conn, alert_id)]
        got = {r.get("channel") for r in rows}
        if all(c in got for c in want_channels):
            return True, rows
        time.sleep(0.4)
    return False, rows


def main() -> int:
    cfg = config.load()
    conn = db.open_db(Path(cfg.db_path))
    print("=" * 72)
    print("微信 ClawBot 通道验收  |  通道=%s 超时=%.0fs"
          % (cfg.weixin_channel, cfg.weixin_timeout_s))
    print("=" * 72)

    # ---------------- A. 通道注册与入口探测 ----------------
    print("\n[A] 通道注册与 openclaw 入口")
    fn = notify.CHANNELS.get("weixin")
    check("A1 weixin 已在通道表", fn is not None,
          "notify.CHANNELS keys=%s" % sorted(notify.CHANNELS))
    cmd, why = notify.openclaw_cmd(cfg)
    check("A2 能定位 openclaw 入口", bool(cmd),
          ("%s  (%s)" % (" ".join(Path(c).name for c in cmd), why)) if cmd else why)
    check("A3 通道名与 openclaw 配置一致", cfg.weixin_channel == "openclaw-weixin",
          cfg.weixin_channel)
    check("A4 超时留够（>12s）", cfg.weixin_timeout_s > 12,
          "%.0fs（实测单条约 8.8s）" % cfg.weixin_timeout_s)

    if not cmd:
        print("\n⚠️  找不到 openclaw，B 段跳过——先确认 `openclaw --version` 能用")
    else:
        # ---------------- B. 端到端两路投递 ----------------
        print("\n[B] 端到端：一条疑似跌倒，微信 + webhook 两路同时投递")
        print("    为什么用 suspected 而不是 confirmed：")
        print("    confirmed 预案的 recipients 是 livein→child→village，首投同住保姆（console），")
        print("    子女要等 90 秒未确认才升级——那验的是升级机制，不是微信通道。")
        print("    suspected 预案 recipients 只有 child，一投就到微信，9 秒出结果。")
        sid = db.start_session(conn, "WX-SMOKE", 0, "test")
        eid = make_event(conn, sid, stage="suspected", score=0.72, track=8)
        if not eid:
            check("B0 事件入库", False, "insert_event 返回空")
        else:
            check("B0 事件入库", True, "event_id=%s" % eid)
            t0 = time.time()
            r = agent.triage_event(conn, cfg, eid, use_llm=False, persist=True)
            aid = (r or {}).get("alert_id")
            lvl = (r or {}).get("level")
            pbid = (r or {}).get("playbook_id") or (r or {}).get("playbook")
            check("B1 定级产生告警", bool(aid),
                  "alert_id=%s level=%s playbook=%s" % (aid, lvl, pbid))

            if aid:
                ok, rows = wait_rows(conn, aid, ("weixin", "webhook"))
                spent = time.time() - t0
                by_ch = {x.get("channel"): x for x in rows}
                wx = by_ch.get("weixin") or {}
                wh = by_ch.get("webhook") or {}

                check("B2 出现 weixin 投递记录", bool(wx),
                      "status=%s target=%s" % (wx.get("status"), (wx.get("target") or "")[:42]))
                check("B3 微信投递成功（网关受理）", wx.get("status") in ("sent", "submitted"),
                      "error=%s" % (wx.get("error") or "无"))
                check("B4 出现 webhook 投递记录", bool(wh), "status=%s" % wh.get("status"))
                check("B5 webhook 投递成功", wh.get("status") in ("sent", "submitted"),
                      "error=%s" % (wh.get("error") or "无"))
                check("B6 两路都齐（含总耗时）", ok and bool(wx) and bool(wh),
                      "%.1fs  共 %d 条投递" % (spent, len(rows)))
                print("      投递明细：")
                for x in rows:
                    print("        %-8s %-6s %-42s %s"
                          % (x.get("channel"), x.get("status"),
                             (x.get("target") or "")[:42], x.get("error") or ""))

        # ---------------- C. 失败可诊断 ----------------
        print("\n[C] 失败路径：target 非法时必须说得出原因，且不炸主流程")
        bad_ok, bad_err = notify.send_weixin("这不是一个微信ID", "x", cfg)
        check("C1 非法 target 被拦下", bad_ok is False, "err=%r" % bad_err)
        check("C2 错误信息可读", bool(bad_err) and len(str(bad_err)) > 3, str(bad_err)[:70])

        # 走一次完整投递，确认失败只影响该条 delivery，告警本身照常落库
        if cmd:
            cfg_bad = config.load()
            # 直接把探测函数换掉，模拟"机器上根本没有 openclaw"。
            # 注意不能靠把配置路径写错来模拟——openclaw_cmd() 设计上会回退到自动探测，
            # 写错路径它反而找得到真入口照样发成功（第一次跑就是这样误判成 PASS 的）。
            orig_cmd = notify.openclaw_cmd
            notify.openclaw_cmd = lambda c=None: ([], "验收模拟：未找到 openclaw")
            try:
                eid3 = make_event(conn, sid, stage="suspected", score=0.72, track=10)
                r3 = agent.triage_event(conn, cfg_bad, eid3, use_llm=False, persist=True)
                aid3 = (r3 or {}).get("alert_id")
                row3 = conn.execute("SELECT * FROM alerts WHERE id=?", (aid3,)).fetchone() \
                    if aid3 else None
                check("C3 通道坏掉时告警仍落库", row3 is not None,
                      "alert_id=%s level=%s"
                      % (aid3, (dict(row3).get("level") if row3 else None)))
                if aid3:
                    ok3, rows3 = wait_rows(conn, aid3, ("weixin",), timeout=25)
                    w3 = next((x for x in rows3 if x.get("channel") == "weixin"), {})
                    check("C4 weixin 记为 failed 且有原因",
                          w3.get("status") == "failed" and bool(w3.get("error")),
                          "status=%s err=%s" % (w3.get("status"),
                                                (w3.get("error") or "")[:60]))
            finally:
                notify.openclaw_cmd = orig_cmd
                notify._OPENCLAW_CACHE.update(cmd=None, why="")

        # ---------------- D. 入口缺失可诊断 ----------------
        print("\n[D] 入口缺失：探测不到时必须报'未找到'，不能抛异常也不能假装成功")
        orig_cmd = notify.openclaw_cmd
        notify.openclaw_cmd = lambda c=None: ([], "验收模拟：未找到 openclaw")
        try:
            ok4, err4 = notify.send_weixin(
                "o9cqsample0000000000000000000@im.wechat", "x", cfg)
        except Exception as e:
            ok4, err4 = "抛异常", "%s: %s" % (type(e).__name__, e)
        finally:
            notify.openclaw_cmd = orig_cmd
        check("D1 不抛异常（返回 False）", ok4 is False, "ok=%r err=%r" % (ok4, err4))
        check("D2 错误信息指向入口问题",
              any(k in str(err4) for k in ("未找到", "不存在", "openclaw")),
              str(err4)[:80])

    # ---------------- 汇总 ----------------
    print("\n" + "=" * 72)
    n_pass = sum(1 for _, ok, _ in RESULTS if ok)
    for name, ok, _ in RESULTS:
        if not ok:
            print("  未通过：%s" % name)
    print("汇总：%d/%d 通过" % (n_pass, len(RESULTS)))
    print("通过 ✅" if n_pass == len(RESULTS) else "有失败项 ❌")
    print("=" * 72)
    return 0 if n_pass == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
