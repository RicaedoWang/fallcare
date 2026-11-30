# -*- coding: utf-8 -*-
"""合并逻辑自检：同一跤绝不能出两条告警（BUG-061）。

为什么要有这个文件：
    /api/agent/triage 一跑就会调 LLM、落真库、还可能发微信。拿它验合并逻辑
    等于每次都要摔一次跤。这里把 _emit_alert 单独拎到内存库上跑，
    五个场景一次跑完，毫秒级，不碰生产数据、不发任何消息。

用法：
    python tools/check_merge.py
"""
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from server import agent, config, db  # noqa: E402


def fresh_conn():
    """内存库，表结构与生产一致。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    # merged_events 是 _migrate() 给老库补的列，SCHEMA 里没有。
    # 自检必须带上它，否则合并查询直接报 no such column。
    conn.execute("ALTER TABLE alerts ADD COLUMN merged_events TEXT")
    return conn


def add_event(conn, eid, stage, trunk, track=1, ago=0):
    conn.execute(
        "INSERT INTO events(id, session_id, seq, type, stage, score, trunk_deg, track,"
        " received_at, fell_from_upright, upright_ago_ms)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (eid, 1, eid, "fall", stage, 0.4, trunk, track, db.now_ms(), 1, ago))
    conn.commit()


def add_alert(conn, eid, level, rule_id, why, minutes_ago=0, merged=None,
              channel="dashboard"):
    conn.execute(
        "INSERT INTO alerts(event_id, level, channel, reason, created_at,"
        " rule_id, rule_why, merged_events) VALUES (?,?,?,?,?,?,?,?)",
        (eid, level, channel, "旧告警", db.now_ms() - minutes_ago * 60000,
         rule_id, why, merged))
    conn.commit()
    return conn.execute("SELECT max(id) FROM alerts").fetchone()[0]


def alerts_of(conn):
    return [dict(r) for r in conn.execute(
        "SELECT id, event_id, level, rule_id, merged_events FROM alerts ORDER BY id")]


def rule(rid, why, level):
    return {"rule_id": rid, "why": why, "level": level}


def case(name, expect, got):
    ok = expect(got)
    print("%s %s" % ("[PASS]" if ok else "[FAIL]", name))
    if not ok:
        print("       实际：%s" % (got,))
    return ok


def main() -> int:
    cfg = config.load()
    cfg.dispatch_enabled = False        # 只验库，不发消息
    cfg.merge_window_s = 300
    results = []

    # ---- 场景 1：真摔先出 L2，之后躺地上又报 suspected L1 ----
    # 这就是实测 alert930 + alert931 的现场，必须只留一条 L2。
    conn = fresh_conn()
    add_event(conn, 1265, "confirmed", 45.3)
    add_event(conn, 1267, "suspected", 61.2)
    agent._emit_alert(conn, cfg, {"id": 1265, "track": 1, "stage": "confirmed",
                                  "score": 0.4},
                      2, "立即联系住户", "端侧实测躯干横躺", info={}, rule=rule(
                          "R-FALL-TEMPORAL", "时序：横躺", 2))
    agent._emit_alert(conn, cfg, {"id": 1267, "track": 1, "stage": "suspected",
                                  "score": 0.32},
                      1, "看一眼画面", "疑似跌倒", info={}, rule=rule(
                          "R-FALL-LOW", "端侧没确认", 1))
    rows = alerts_of(conn)
    results.append(case(
        "L2 之后来 L1 的 suspected，只保留一条且级别不降",
        lambda r: len(r) == 1 and r[0]["level"] == 2
        and r[0]["rule_id"] == "R-FALL-TEMPORAL",
        rows))

    # ---- 场景 2：先 L1，后升级成 L2 ----
    # 级别必须跟上来，家属不能因为"第一条是 L1"就永远只收到提醒。
    conn = fresh_conn()
    add_event(conn, 1300, "suspected", 40.0)
    add_event(conn, 1301, "confirmed", 88.0)
    agent._emit_alert(conn, cfg, {"id": 1300, "track": 1, "stage": "suspected",
                                  "score": 0.3},
                      1, "看一眼画面", "疑似跌倒", info={}, rule=rule("R-FALL-LOW", "没确认", 1))
    agent._emit_alert(conn, cfg, {"id": 1301, "track": 1, "stage": "confirmed",
                                  "score": 0.5},
                      2, "立即联系住户", "端侧实测躯干横躺", info={}, rule=rule(
                          "R-FALL-TEMPORAL", "时序：横躺", 2))
    rows = alerts_of(conn)
    results.append(case(
        "L1 之后升级 L2，级别与规则一起换新",
        lambda r: len(r) == 1 and r[0]["level"] == 2
        and r[0]["rule_id"] == "R-FALL-TEMPORAL"
        and r[0]["event_id"] == 1301,
        rows))

    # ---- 场景 3：不同 track 不许合并 ----
    # 地上躺着的和门口走过的不是一个人，合并等于把两个人的事混账。
    conn = fresh_conn()
    add_event(conn, 1310, "confirmed", 45.0, track=1)
    add_event(conn, 1311, "confirmed", 45.0, track=2)
    agent._emit_alert(conn, cfg, {"id": 1310, "track": 1, "stage": "confirmed",
                                  "score": 0.4},
                      2, "立即联系住户", "A 摔了", info={}, rule=rule("R-FALL-TEMPORAL", "x", 2))
    agent._emit_alert(conn, cfg, {"id": 1311, "track": 2, "stage": "confirmed",
                                  "score": 0.4},
                      2, "立即联系住户", "B 摔了", info={}, rule=rule("R-FALL-TEMPORAL", "x", 2))
    results.append(case(
        "不同 track 各留一条，不合并",
        lambda r: len(r) == 2, alerts_of(conn)))

    # ---- 场景 4：窗口外不合并 ----
    # 十分钟前的跤和现在这一跤是两件事，合并会把新跤藏进旧告警里。
    conn = fresh_conn()
    add_event(conn, 1320, "confirmed", 45.0)
    add_event(conn, 1321, "confirmed", 45.0)
    add_alert(conn, 1320, 2, "R-FALL-TEMPORAL", "十分钟前那跤", minutes_ago=10)
    agent._emit_alert(conn, cfg, {"id": 1321, "track": 1, "stage": "confirmed",
                                  "score": 0.4},
                      2, "立即联系住户", "新的跤", info={}, rule=rule("R-FALL-TEMPORAL", "x", 2))
    results.append(case(
        "窗口外的旧告警不参与合并",
        lambda r: len(r) == 2, alerts_of(conn)))

    # ---- 场景 5：L0 占位不许把真告警拉低 ----
    # L0 占位是给 pending() 判重用的（BUG-052），它不打扰家属，
    # 但也不能成为合并目标，否则真告警会被它"吸收"成 L0。
    conn = fresh_conn()
    add_event(conn, 1330, "uncertain", -1.0)
    add_event(conn, 1331, "confirmed", 45.0)
    add_alert(conn, 1330, 0, None, "L0 只记录", channel="none")
    agent._emit_alert(conn, cfg, {"id": 1331, "track": 1, "stage": "confirmed",
                                  "score": 0.4},
                      2, "立即联系住户", "真摔", info={}, rule=rule("R-FALL-TEMPORAL", "x", 2))
    rows = alerts_of(conn)
    results.append(case(
        "L0 占位不参与合并，真告警独立成条",
        lambda r: len(r) == 2 and max(x["level"] for x in r) == 2, rows))

    print("\n%d/%d 通过" % (sum(results), len(results)))
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
