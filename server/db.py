#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
db.py —— FallCare 事件库（SQLite）

为什么用「会话 + seq」做唯一键，而不是直接用 seq
------------------------------------------------
端侧的 seq 从 1 开始、重启归零。如果拿 seq 当主键，板子一重启，
新事件的 seq 就会撞上上一轮的老事件，全被当成重复丢掉——这是最隐蔽的一类丢数据。
所以真正的主键是自增 id，去重键退化成 (session_id, seq)：
同一次收包会话内重复（就是重传）会被吞掉，跨会话的同号事件各自留存。

用法
----
    from server import db
    conn = db.open_db(cfg.db_path)
    sid = db.start_session(conn, "COM5", 921600, "live")
    ok = db.insert_event(conn, sid, evt, thumb_path)
    db.end_session(conn, sid)
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id     INTEGER NOT NULL,
    seq            INTEGER NOT NULL,
    dev            TEXT,
    ts             INTEGER,
    received_at    INTEGER,
    type           TEXT,
    stage          TEXT,
    score          REAL,
    p_fall         REAL,
    trunk_deg      REAL,
    head_below_hip INTEGER,
    leg_ext        REAL,
    frames         INTEGER,
    fell_from_upright INTEGER,
    upright_ago_ms INTEGER,
    bbox           TEXT,
    track          INTEGER,
    thumb_len      INTEGER,
    thumb_path     TEXT,
    source         TEXT DEFAULT 'live',
    raw            TEXT,
    UNIQUE(session_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_events_ts      ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_recv    ON events(received_at);
CREATE INDEX IF NOT EXISTS idx_events_type    ON events(type, stage);
CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id);

CREATE TABLE IF NOT EXISTS verdicts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id   INTEGER NOT NULL,
    reviewer   TEXT,
    model      TEXT,
    verdict    TEXT,
    confidence REAL,
    latency_ms INTEGER,
    raw        TEXT,
    created_at INTEGER,
    UNIQUE(event_id, reviewer)
);
CREATE INDEX IF NOT EXISTS idx_verdict_event ON verdicts(event_id);

CREATE TABLE IF NOT EXISTS alerts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id    INTEGER,
    level       INTEGER,
    channel     TEXT,
    reason      TEXT,
    created_at  INTEGER,
    ack_at      INTEGER,
    rule_id     TEXT,
    rule_why    TEXT,
    false_alarm INTEGER DEFAULT 0,
    false_alarm_at INTEGER,
    -- 上下文信号（2026-11-30）：Agent 提出的、经 SQL 复核通过的事实（JSON）。
    -- 这是「Agent 到底有没有用」的唯一实证，没有它贡献无法度量。
    context_signals TEXT,
    -- Agent 对最终级别的影响：+1 抬级 / -1 压级 / 0 无变化。
    agent_delta INTEGER,
    -- 延迟投递（2026-12-01）：非 NULL 且未到期时 dispatch 不出队，由 sweep 补发。
    deferred_until INTEGER
);
CREATE INDEX IF NOT EXISTS idx_alerts_created ON alerts(created_at);
-- 注意：false_alarm_at 的索引放在 _migrate() 里建。
-- 老库的 alerts 表没有这一列，在 SCHEMA 里建索引会在补列之前就炸。

CREATE TABLE IF NOT EXISTS sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    port       TEXT,
    baud       INTEGER,
    source     TEXT,
    started_at INTEGER,
    ended_at   INTEGER,
    evt_count  INTEGER DEFAULT 0,
    thumb_count INTEGER DEFAULT 0,
    bad_count  INTEGER DEFAULT 0,
    dup_count  INTEGER DEFAULT 0
);

-- 预案库：告警定级之后「该按什么流程办、找谁、多久没人理就升级」
CREATE TABLE IF NOT EXISTS playbooks (
    id               TEXT PRIMARY KEY,
    name             TEXT,
    match_type       TEXT,          -- fall / still / *（通配）
    match_stage      TEXT,          -- confirmed / suspected / *
    min_level        INTEGER,       -- 适用最低等级
    steps            TEXT,          -- JSON 数组：给值班人员的处置步骤
    recipients       TEXT,          -- JSON 数组：收件人层级顺序，如 ["livein","child"]
    escalate_after_s INTEGER,       -- 投递后多久无人 ack 就升级
    ack_window_s     INTEGER,       -- 收件人点「我知道了」的有效窗口
    template         TEXT           -- 文案模板（{占位符} 形式）
);
CREATE INDEX IF NOT EXISTS idx_playbook_match ON playbooks(match_type, match_stage, min_level);

-- 投递台账：一条告警发给谁、走哪条通道、成没成、什么时候被 ack
-- 这张表是「通知不是写着好看」的唯一证据，也是升级逻辑的判据来源
CREATE TABLE IF NOT EXISTS deliveries (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id      INTEGER NOT NULL,
    playbook_id   TEXT,
    tier          TEXT,             -- resident / livein / child / village
    member_id     TEXT,
    channel       TEXT,             -- webhook / console / sms / email
    target        TEXT,             -- 具体收件地址或掩码手机号
    status        TEXT,             -- queued / sent / failed / acked / skipped
    payload       TEXT,             -- 实际发出去的正文
    created_at    INTEGER,
    sent_at       INTEGER,
    ack_at        INTEGER,
    deadline_at   INTEGER,          -- 超过此刻仍未 ack -> 升级
    escalated_from INTEGER,         -- 由哪条 delivery 升级而来
    error         TEXT
);
CREATE INDEX IF NOT EXISTS idx_deliv_alert  ON deliveries(alert_id);
CREATE INDEX IF NOT EXISTS idx_deliv_status ON deliveries(status, deadline_at);

-- 日报 / 月报（T-806）
-- 硬规矩：metrics 全部由 SQL 算出并原样落库，模型只能基于 metrics 写话。
-- 所以这张表存两份东西——「算出来的数」和「写出来的话」，出问题能立刻对账，
-- 而不是只剩一段看不出真假的自然语言。
CREATE TABLE IF NOT EXISTS reports (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    period       TEXT,          -- day / month
    start_ts     INTEGER,       -- 统计区间起点（毫秒）
    end_ts       INTEGER,
    label        TEXT,          -- 人类可读区间，如 2026-11-14
    metrics      TEXT,          -- JSON：全部由 SQL 算出
    summary      TEXT,          -- 模型写的那段话
    verify       TEXT,          -- 数字校验结果：ok / mismatch / template
    model        TEXT,
    created_at   INTEGER
);
"""


def now_ms() -> int:
    return int(time.time() * 1000)


def open_db(path: Path) -> sqlite3.Connection:
    """打开并建表。check_same_thread=False 是必须的：收包线程和 HTTP 线程共用一个连接。"""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")     # 读写并发更稳
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()
    return conn


def _migrate(conn) -> None:
    """给老库补列。CREATE TABLE IF NOT EXISTS 不会动已存在的表，只能手工迁徙。

    leg_ext 是判据③从「头低于髋」改成「下肢伸展度」后新增的列——老库里那批
    head_below_hip 数据保留不动，语义上它不再是判定依据，只作为观察量。
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(events)").fetchall()}
    if "leg_ext" not in cols:
        conn.execute("ALTER TABLE events ADD COLUMN leg_ext REAL")

    # 「两者结合」裁决（2026-11-16）：端侧显式上报的时序跃迁证据。
    # fell_from_upright=1 表示「上电后确实直立过→现在横躺」（先竖后横），
    # upright_ago_ms 是最近一次直立距今多久，越小越像「刚摔」。
    if "fell_from_upright" not in cols:
        conn.execute("ALTER TABLE events ADD COLUMN fell_from_upright INTEGER")
    if "upright_ago_ms" not in cols:
        conn.execute("ALTER TABLE events ADD COLUMN upright_ago_ms INTEGER")

    # 事件钉帧（方案 §5.5 第②步）：把事件前后各若干秒的帧留在磁盘上，
    # 文件名列表存这里。为什么不建新表：一条事件对应一组帧，是 1:N 但
    # 从来没被单独查询过，拆表只会多一次 join。
    if "frames_json" not in cols:
        conn.execute("ALTER TABLE events ADD COLUMN frames_json TEXT")

    # 每帧相对事件时刻的秒数（JSON 数组）。多帧视觉复核必须知道先后，
    # 否则模型看到的只是"几张图"，判断不了"人是不是越来越低"。
    if "frames_ts" not in cols:
        conn.execute("ALTER TABLE events ADD COLUMN frames_ts TEXT")

    # alerts 的溯源与误报列（T-802 / T-805 新增）。
    # CREATE TABLE IF NOT EXISTS 对已存在的表无效，老库必须逐列补。
    acols = {r[1] for r in conn.execute("PRAGMA table_info(alerts)").fetchall()}
    for name, ddl in (
        ("rule_id", "TEXT"),              # 哪条规则把它定成这一级
        ("rule_why", "TEXT"),             # 那条规则的理由
        ("false_alarm", "INTEGER DEFAULT 0"),
        ("false_alarm_at", "INTEGER"),
        # 同类合并被并进来的事件 id 列表（JSON 数组）。合并时证据画面会切到
        # 最新那条，但旧事件也要能追溯，所以把历史 event_id 都记下来。
        ("merged_events", "TEXT"),
        # 上下文信号（2026-11-30）：Agent 提出的、经 SQL 复核通过的事实。
        # 这是「Agent 到底有没有用」的唯一实证——没有它，贡献无法度量。
        ("context_signals", "TEXT"),
        # Agent 对最终级别的影响：+1 抬级 / -1 压级 / 0 无变化。
        ("agent_delta", "INTEGER"),
        # 延迟投递（2026-12-01，B 方案）：非 NULL 且大于当前时间时，dispatch 不出队，
        # 由 sweep 到期补发。**级别不变，只改通知节奏**——躺沙发这类"确认误报但
        # 也不敢说绝对安全"的事件，不值得半夜把家属叫起来看画面。
        ("deferred_until", "INTEGER"),
    ):
        if name not in acols:
            conn.execute("ALTER TABLE alerts ADD COLUMN %s %s" % (name, ddl))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_false ON alerts(false_alarm_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_defer ON alerts(deferred_until)")

    # reports 的查询索引也放这里。老库执行上面的 executescript 时 reports 表是新建的，
    # 但索引写在这里更稳——万一以后 reports 也要加列，迁移逻辑有统一落脚点。
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reports_period ON reports(period, end_ts)")


# --------------------------------------------------------------------------
# 会话
# --------------------------------------------------------------------------
def start_session(conn, port: str, baud: int, source: str = "live") -> int:
    cur = conn.execute(
        "INSERT INTO sessions(port, baud, source, started_at) VALUES (?,?,?,?)",
        (port, baud, source, now_ms()),
    )
    conn.commit()
    return int(cur.lastrowid)


def end_session(conn, session_id: int) -> None:
    conn.execute("UPDATE sessions SET ended_at=? WHERE id=?", (now_ms(), session_id))
    conn.commit()


def bump(conn, session_id: int, field: str, n: int = 1) -> None:
    assert field in ("evt_count", "thumb_count", "bad_count", "dup_count")
    conn.execute("UPDATE sessions SET %s = %s + ? WHERE id=?" % (field, field), (n, session_id))
    conn.commit()


# --------------------------------------------------------------------------
# 事件
# --------------------------------------------------------------------------
def insert_event(conn, session_id: int, evt: dict, thumb_path: str = None,
                 source: str = "live") -> tuple:
    """插入一条事件。返回 (是否新插入, event_id)。

    重复（同一会话内 seq 已存在）返回 (False, 已存在的 id)，不报错。
    这是重传场景的正常路径，不是异常。
    """
    ev = evt.get("ev") or {}
    bbox = evt.get("bbox")
    cur = conn.execute(
        """INSERT OR IGNORE INTO events
           (session_id, seq, dev, ts, received_at, type, stage, score,
            p_fall, trunk_deg, head_below_hip, leg_ext, frames,
            fell_from_upright, upright_ago_ms, bbox, track,
            thumb_len, thumb_path, source, raw)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            session_id, evt.get("seq"), evt.get("dev"), evt.get("ts"), now_ms(),
            evt.get("type"), evt.get("stage"), evt.get("score"),
            ev.get("p_fall"), ev.get("trunk_deg"), ev.get("head_below_hip"),
            ev.get("leg_ext"), ev.get("frames"),
            ev.get("fell_from_upright"), ev.get("upright_ago_ms"),
            json.dumps(bbox) if bbox is not None else None,
            evt.get("track"), evt.get("thumb"), thumb_path, source,
            json.dumps(evt, ensure_ascii=False),
        ),
    )
    conn.commit()
    if cur.rowcount == 0:                       # INSERT OR IGNORE 被忽略
        row = conn.execute(
            "SELECT id FROM events WHERE session_id=? AND seq=?",
            (session_id, evt.get("seq")),
        ).fetchone()
        return False, (row["id"] if row else None)
    return True, int(cur.lastrowid)


def attach_thumb(conn, event_id: int, thumb_path: str, thumb_len: int) -> None:
    conn.execute(
        "UPDATE events SET thumb_path=?, thumb_len=? WHERE id=?",
        (thumb_path, thumb_len, event_id),
    )
    conn.commit()


def attach_frames(conn, event_id: int, names: list, thumb_path: str,
                  thumb_len: int, frame_ts: list = None) -> None:
    """回写事件钉帧结果。

    缩略图只在"之前没有"时才写：板子抓的高质量图（GRAB）比 5 fps 预览帧清楚得多，
    不能让环形缓冲里的帧把它顶掉。

    frame_ts 是每帧相对事件时刻的秒数，多帧视觉复核要靠它告诉模型先后顺序。
    老事件没有这一列（迁移前钉的帧），留空即可，复核时按等间隔近似。
    """
    conn.execute(
        """UPDATE events
              SET frames_json=?,
                  frames_ts=?,
                  thumb_path=COALESCE(NULLIF(thumb_path,''), ?),
                  thumb_len=COALESCE(NULLIF(thumb_len,0), ?)
            WHERE id=?""",
        (json.dumps(names, ensure_ascii=False),
         json.dumps(frame_ts, ensure_ascii=False) if frame_ts is not None else None,
         thumb_path, thumb_len, event_id),
    )
    conn.commit()


def find_event_by_seq(conn, seq: int, session_id: int = None):
    if session_id is None:
        return conn.execute(
            "SELECT * FROM events WHERE seq=? ORDER BY id DESC LIMIT 1", (seq,)
        ).fetchone()
    return conn.execute(
        "SELECT * FROM events WHERE seq=? AND session_id=?", (seq, session_id)
    ).fetchone()


def query_events(conn, type_: str = None, stage: str = None,
                 from_ts: int = None, to_ts: int = None,
                 session_id: int = None, limit: int = 200) -> list:
    sql = "SELECT * FROM events WHERE 1=1"
    args = []
    if type_:
        sql += " AND type=?"
        args.append(type_)
    if stage:
        sql += " AND stage=?"
        args.append(stage)
    if from_ts is not None:
        sql += " AND received_at>=?"
        args.append(from_ts)
    if to_ts is not None:
        sql += " AND received_at<=?"
        args.append(to_ts)
    if session_id is not None:
        sql += " AND session_id=?"
        args.append(session_id)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    return conn.execute(sql, args).fetchall()


def count_events(conn, session_id: int = None) -> int:
    if session_id is None:
        return conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
    return conn.execute(
        "SELECT COUNT(*) c FROM events WHERE session_id=?", (session_id,)
    ).fetchone()["c"]


# --------------------------------------------------------------------------
# 复核 / 告警
# --------------------------------------------------------------------------
def add_verdict(conn, event_id: int, reviewer: str, model: str, verdict: str,
                confidence: float, latency_ms: int, raw: str = "") -> None:
    conn.execute(
        """INSERT OR REPLACE INTO verdicts
           (event_id, reviewer, model, verdict, confidence, latency_ms, raw, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (event_id, reviewer, model, verdict, confidence, latency_ms, raw, now_ms()),
    )
    conn.commit()


def get_verdict(conn, event_id: int):
    return conn.execute(
        "SELECT * FROM verdicts WHERE event_id=? ORDER BY id DESC LIMIT 1", (event_id,)
    ).fetchone()


def add_alert(conn, event_id: int, level: int, channel: str, reason: str,
              rule_id: str = None, rule_why: str = None,
              context_signals: str = None, agent_delta: int = None,
              deferred_until: int = None) -> int:
    """落一条告警。rule_id / rule_why 是「凭什么定这一级」的溯源，不是装饰：

    没有它，汇报时只能说"系统判了 L2"；有它，能说"R-FALL-HIGH 判的，
    因为 confirmed 且 score 0.96 ≥ 0.55"。老师追问时差的就是这一句。

    context_signals / agent_delta 是「Agent 到底贡献了什么」的实证：
    前者存经 SQL 复核通过的信号（JSON），后者存它对级别的影响方向。
    没有这两列，被问「Agent 是不是过度设计」时只能靠嘴说。

    deferred_until（2026-12-01，B 方案）：延迟到某个时刻才发。级别照旧是 L1，
    只是不立刻惊动人——躺沙发和真摔在级别上分不开，但在"该不该半夜叫醒家属"上
    可以分开。NULL 表示立即投递。
    """
    cur = conn.execute(
        "INSERT INTO alerts(event_id, level, channel, reason, created_at, "
        "rule_id, rule_why, context_signals, agent_delta, deferred_until) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (event_id, level, channel, reason, now_ms(), rule_id, rule_why,
         context_signals, agent_delta, deferred_until),
    )
    conn.commit()
    return int(cur.lastrowid)


def due_deferred_alerts(conn, now: int = None) -> list:
    """取出该补发的延迟告警。

    两种会被取出：
      1. 延迟期已到（deferred_until <= now）
      2. 延迟期未到，但**同一 track 已经出了 L2** —— 必须提前发。
         不能出现"家属先收到『确认跌倒』，半小时后才收到半小时前那条提醒"的时序，
         否则他看到的是一条没有来龙去脉的孤零零的 L2。

    只取还没投递过的（deliveries 里没有记录的），已发过的不重复。
    """
    t = int(now if now is not None else now_ms())
    rows = conn.execute(
        "SELECT a.*, e.track AS _track FROM alerts a "
        "LEFT JOIN events e ON e.id = a.event_id "
        "WHERE a.deferred_until IS NOT NULL AND a.deferred_until > 0 "
        "  AND a.false_alarm = 0 "
        "  AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.alert_id = a.id) "
        "ORDER BY a.deferred_until").fetchall()
    out = []
    for r in rows:
        a = dict(r)
        due = int(a["deferred_until"]) <= t
        if not due:
            # 同 track 是否已经有更高的 L2 告警（且不是它自己）
            track = a.get("_track")
            if track is not None:
                hit = conn.execute(
                    "SELECT 1 FROM alerts a2 LEFT JOIN events e2 ON e2.id = a2.event_id "
                    "WHERE a2.level >= 2 AND a2.id != ? AND e2.track = ? "
                    "AND a2.created_at >= ? LIMIT 1",
                    (a["id"], track, int(a.get("created_at") or 0))).fetchone()
                if not hit:
                    continue
            else:
                continue
        out.append(a)
    return out


def mark_false_alarm(conn, alert_id: int, note: str = "") -> int:
    """标记误报（T-805 第 3 层）。

    同时把这条告警下还挂着的投递标成 false_alarm —— 否则后台升级巡视会
    认为"没人确认"，继续往上一级推送，等于你说了它错它还在喊人。
    """
    t = now_ms()
    cur = conn.execute(
        "UPDATE alerts SET false_alarm=1, false_alarm_at=? WHERE id=?", (t, alert_id))
    if cur.rowcount:
        conn.execute(
            "UPDATE deliveries SET status='false_alarm', ack_at=? "
            "WHERE alert_id=? AND status IN ('sent','submitted','queued')", (t, alert_id))
    conn.commit()
    return cur.rowcount


def recent_false_alarm(conn, track: int, window_ms: int):
    """该轨道在窗口内最近一次被标误报的告警。用于「别马上又喊一遍」。"""
    if track is None:
        return None
    return conn.execute(
        "SELECT a.id, a.false_alarm_at FROM alerts a JOIN events e ON e.id=a.event_id "
        "WHERE e.track=? AND a.false_alarm=1 AND a.false_alarm_at>=? "
        "ORDER BY a.false_alarm_at DESC LIMIT 1",
        (track, now_ms() - window_ms)).fetchone()


def false_alarm_stats(conn, limit_days: int = 30) -> list:
    """按 (类型, 轨道) 统计误报，供日报给阈值建议。只统计，不自动调阈值。"""
    since = now_ms() - limit_days * 86_400_000
    return conn.execute(
        """SELECT e.type AS type, e.track AS track, COUNT(*) AS n,
                  MAX(a.false_alarm_at) AS last_at
           FROM alerts a JOIN events e ON e.id = a.event_id
           WHERE a.false_alarm=1 AND a.false_alarm_at>=?
           GROUP BY e.type, e.track ORDER BY n DESC""", (since,)).fetchall()


def recent_alerts(conn, limit: int = 20, include_l0: bool = False) -> list:
    """最近的告警，默认剔除 L0 占位记录。

    L0 是「只记录、无需告警」的占位（BUG-052 要求它落 alerts 表占位、防守护进程
    死循环），但它不该出现在家属端的告警列表里刷屏。家属只关心 level≥1 的、真正
    需要 TA 处理的事。默认 include_l0=False，只有后台/调试接口显式传 True 才带出。
    """
    if include_l0:
        return conn.execute(
            "SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return conn.execute(
        "SELECT * FROM alerts WHERE level > 0 ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()


def get_alert(conn, alert_id: int):
    """单条告警。列表接口有 limit 上限，详情页不能靠它捞。"""
    return conn.execute("SELECT * FROM alerts WHERE id=?", (alert_id,)).fetchone()


# --------------------------------------------------------------------------
# 预案库 / 投递台账（T-803、T-804）
# --------------------------------------------------------------------------
def upsert_playbook(conn, pb: dict) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO playbooks
           (id, name, match_type, match_stage, min_level, steps, recipients,
            escalate_after_s, ack_window_s, template)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (
            pb["id"], pb.get("name"), pb.get("match_type", "*"), pb.get("match_stage", "*"),
            int(pb.get("min_level", 0)),
            json.dumps(pb.get("steps", []), ensure_ascii=False),
            json.dumps(pb.get("recipients", ["child"]), ensure_ascii=False),
            int(pb.get("escalate_after_s", 90)), int(pb.get("ack_window_s", 300)),
            pb.get("template", ""),
        ),
    )
    conn.commit()


def pick_playbook(conn, type_: str, stage: str, level: int):
    """挑最贴合当前事件的预案。

    匹配优先级：类型+阶段全中 > 类型中 > 通配；同精度下 min_level 越大越优先。
    这样"确认跌倒"不会误用"疑似跌倒"的温和流程。

    BUG-069（2026-12-01 C2 实测）：合并会把 `alerts.event_id` 换成最新那条事件，
    而最新那条不一定是高级别的。`alert#975`/`#978` 级别都是 2，但 event_id 指向
    stage=suspected 的事件，于是匹配到 `fall_suspected`（收件人只有 child），
    **同住的 livein 永远收不到这条"确认跌倒"**。
    所以级别 >= 2 时先按 min_level 过滤：级别是结论，不能被 stage 降级。
    """
    rows = conn.execute(
        "SELECT * FROM playbooks WHERE min_level<=? ORDER BY min_level DESC", (level,)
    ).fetchall()
    if int(level) >= 2:
        strict = [r for r in rows if int(r["min_level"]) >= 2]
        if strict:
            rows = strict
    best, best_score = None, -1
    for r in rows:
        mt, ms = r["match_type"], r["match_stage"]
        if mt not in ("*", type_):
            continue
        if ms not in ("*", stage):
            continue
        score = (0 if mt == "*" else 2) + (0 if ms == "*" else 1)
        if score > best_score:
            best, best_score = r, score
    # 过滤后 stage 对不上也不能返回 None：那等于"确认跌倒了却没有预案"，
    # 比选错预案更糟（家属一条都收不到）。退回该级别的第一条。
    if best is None and rows:
        best = rows[0]
    return best


def add_delivery(conn, alert_id: int, tier: str, channel: str, target: str,
                 payload: str = "", playbook_id: str = None, member_id: str = None,
                 status: str = "queued", deadline_at: int = None,
                 escalated_from: int = None) -> int:
    cur = conn.execute(
        """INSERT INTO deliveries
           (alert_id, playbook_id, tier, member_id, channel, target, status,
            payload, created_at, deadline_at, escalated_from)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (alert_id, playbook_id, tier, member_id, channel, target, status,
         payload, now_ms(), deadline_at, escalated_from),
    )
    conn.commit()
    return int(cur.lastrowid)


def mark_delivery(conn, delivery_id: int, status: str, error: str = None,
                  sent_at: int = None, ack_at: int = None) -> None:
    """更新投递状态。**终态保护**：acked / false_alarm 一旦写上就不再被覆盖。

    为什么必须保护（BUG-015，2026-11-14 实测踩到）：
    投递是异步线程干的，一次 webhook 可能卡 6 秒。这段窗口里家属点了"误报"，
    mark_false_alarm 把这一行改成 false_alarm；6 秒后投递线程回过神来，
    又把它改回 sent —— 结果后台升级巡视认为"发出去但没人确认"，
    继续往子女、村委升级。等于你说了它错，它还在替你喊人。
    """
    protected = ("acked", "false_alarm")
    sets, args = ["status=?"], [status]
    if error is not None:
        sets.append("error=?")
        args.append(str(error)[:400])
    if sent_at is not None:
        sets.append("sent_at=?")
        args.append(sent_at)
    if ack_at is not None:
        sets.append("ack_at=?")
        args.append(ack_at)
    args.append(delivery_id)
    where = "id=?"
    if status not in protected:
        where += " AND status NOT IN ('acked','false_alarm')"
    conn.execute("UPDATE deliveries SET %s WHERE %s" % (",".join(sets), where), args)
    conn.commit()


def deliveries_for_alert(conn, alert_id: int) -> list:
    return conn.execute(
        "SELECT * FROM deliveries WHERE alert_id=? ORDER BY id", (alert_id,)
    ).fetchall()


def overdue_deliveries(conn, now: int = None) -> list:
    """到期未 ack、且尚未被升级过的投递。

    三个排除条件缺一不可：
      · 告警已被 ack（alerts.ack_at 非空）→ 不必再升级；
      · 告警已被标误报（alerts.false_alarm=1）→ 家属说了是误报，还升级就是骚扰；
      · 这条 delivery 已经派生出一条升级投递 → 不重复升级。
    """
    now = now_ms() if now is None else now
    return conn.execute(
        """SELECT d.* FROM deliveries d
           JOIN alerts a ON a.id = d.alert_id
           WHERE d.status IN ('sent','submitted') AND d.deadline_at IS NOT NULL AND d.deadline_at<=?
             AND a.ack_at IS NULL
             AND COALESCE(a.false_alarm, 0) = 0
             AND NOT EXISTS (SELECT 1 FROM deliveries x WHERE x.escalated_from=d.id)
           ORDER BY d.id""",
        (now,),
    ).fetchall()


def ack_alert(conn, alert_id: int, note: str = "") -> int:
    """确认告警。把该告警下所有待确认的投递一并标 acked，并停掉升级计时。

    返回 1 表示本次真的从「未确认」变成「已确认」；0 表示本来就没这条告警，
    或者已经确认过了——调用方据此决定回 200 还是 404（保持"二次 ack 报 404"的既有语义）。
    """
    t = now_ms()
    cur = conn.execute("UPDATE alerts SET ack_at=? WHERE id=? AND ack_at IS NULL",
                       (t, alert_id))
    if cur.rowcount:
        conn.execute(
            "UPDATE deliveries SET status='acked', ack_at=? "
            "WHERE alert_id=? AND status IN ('sent','submitted','queued')", (t, alert_id))
    conn.commit()
    return cur.rowcount


# --------------------------------------------------------------------------
# 统计
# --------------------------------------------------------------------------
def stats(conn) -> dict:
    day_start = now_ms() - 24 * 3600 * 1000
    total = conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
    today = conn.execute(
        "SELECT COUNT(*) c FROM events WHERE received_at>=?", (day_start,)
    ).fetchone()["c"]
    by_type = {
        r["type"]: r["c"]
        for r in conn.execute(
            "SELECT type, COUNT(*) c FROM events GROUP BY type"
        ).fetchall()
    }
    alerts = conn.execute("SELECT COUNT(*) c FROM alerts").fetchone()["c"]
    reviewed = conn.execute("SELECT COUNT(*) c FROM verdicts").fetchone()["c"]
    return {
        "events_total": total,
        "events_24h": today,
        "by_type": by_type,
        "alerts_total": alerts,
        "reviewed": reviewed,
    }


# --------------------------------------------------------------------------
# 报表（T-806）
# --------------------------------------------------------------------------
def save_report(conn, period: str, start_ts: int, end_ts: int, label: str,
                metrics: dict, summary: str, verify: str, model: str = "") -> int:
    """落一份报表。metrics 是 SQL 算出的原始数，summary 是模型写的话，分开存。"""
    import json as _json
    cur = conn.execute(
        "INSERT INTO reports(period,start_ts,end_ts,label,metrics,summary,verify,model,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (period, start_ts, end_ts, label,
         _json.dumps(metrics, ensure_ascii=False), summary, verify, model, now_ms()),
    )
    conn.commit()
    return cur.lastrowid


def get_report(conn, report_id: int = None, period: str = None) -> dict:
    """取一份报表。给了 id 取指定那份，否则取该周期最新一份。"""
    import json as _json
    if report_id is not None:
        r = conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()
    elif period:
        r = conn.execute(
            "SELECT * FROM reports WHERE period=? ORDER BY end_ts DESC LIMIT 1", (period,)
        ).fetchone()
    else:
        r = conn.execute("SELECT * FROM reports ORDER BY id DESC LIMIT 1").fetchone()
    if r is None:
        return None
    d = dict(r)
    try:
        d["metrics"] = _json.loads(d.get("metrics") or "{}")
    except ValueError:
        d["metrics"] = {}
    return d


def list_reports(conn, period: str = None, limit: int = 10) -> list:
    import json as _json
    sql = "SELECT id,period,start_ts,end_ts,label,verify,created_at,summary FROM reports"
    args = []
    if period:
        sql += " WHERE period=?"
        args.append(period)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    return [dict(r) for r in conn.execute(sql, args).fetchall()]
