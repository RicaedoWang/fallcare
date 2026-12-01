#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dispatch.py —— 告警处置工作流（T-803）

老师那句话："工作流编排这个人是谁，然后去找联系方式，你知识库里面有哪些、
该如何处理"。翻成人话就是这条链：

    告警定级 → 查预案 → 挑收件人 → 填文案 → 真发出去 → 等 ack → 没人理就升级

在写这个文件之前，`agent.py` 的 `finalize()` 只是往 `alerts` 表写了一个字典，
`channel="sms+wechat"` 是个字符串标签，**全仓库没有任何发送代码**。
这里补的就是那根管子。

设计上的三条硬规矩
------------------
1. **投递失败不许影响定级入库**。调用方必须 try/except 包住，本模块内部也全部
   吃掉异常——`alerts` 落库是这个系统的底线，通知是锦上添花。
2. **文案模板优先，模型只负责润色**。老师上一场刚批评过"AI 味"，所以正文
   由 playbooks.json 的模板渲染，模型挂了文案照样成立。
3. **每条投递都留痕**。`deliveries` 一行一条，含 status/sent_at/deadline_at，
   这张表就是"通知真的存在"的唯一证据，也是升级逻辑的判据来源。

用法
----
    from server import dispatch
    dispatch.dispatch(conn, cfg, alert_id=12)      # 立即投递
    dispatch.sweep(conn, cfg)                      # 扫一遍超时未 ack 的，做升级
    dispatch.start_watcher(cfg)                    # 后台线程自动扫
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from . import db, notify

TYPE_CN = {
    "fall": "跌倒",
    "sit": "久坐",
    "presence": "有人活动",
    "still": "长时间静止",
    "noise": "异响",
}

TIER_CN = {
    "resident": "本人",
    "livein": "同住人员",
    "child": "子女",
    "village": "村委值班",
}

LEVEL_CN = {0: "L0 记录", 1: "L1 提醒", 2: "L2 告警"}


# --------------------------------------------------------------------------
# 配置装载
# --------------------------------------------------------------------------
def ensure_playbooks(conn, cfg) -> int:
    """把 data/playbooks.json 灌进 playbooks 表。返回条数。

    文件不存在时用内置最小集兜底——宁可流程粗糙，也不能没有流程。
    """
    p = Path(getattr(cfg, "data_dir", "data")) / "playbooks.json"
    items = []
    if p.exists():
        try:
            items = json.loads(p.read_text(encoding="utf-8")).get("playbooks", [])
        except Exception as e:
            print("[dispatch] playbooks.json 解析失败：%s，改用内置最小集" % e, flush=True)
    if not items:
        items = [{
            "id": "generic_alert", "name": "通用兜底",
            "match_type": "*", "match_stage": "*", "min_level": 1,
            "steps": ["查看看板确认情况", "必要时联系住户"],
            "recipients": ["child"], "escalate_after_s": 90, "ack_window_s": 300,
            "template": "【FallCare】{level_name}\n{name} {time}\n{type_cn} {score}\n{reason}",
        }]
    for it in items:
        db.upsert_playbook(conn, it)
    return len(items)


def load_members(cfg) -> list:
    """读联系人表。真接人脸档案库时，这里换成查 members 表即可，上层不动。"""
    p = Path(getattr(cfg, "data_dir", "data")) / "contacts.json"
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("members", [])
    except Exception:
        return []


def load_profile(cfg) -> dict:
    """住户档案，用于文案里的年龄/是否独居。缺档案就老实写"未录入"。"""
    p = Path(getattr(cfg, "data_dir", "data")) / "profile.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def members_of_tier(cfg, tier: str) -> list:
    return [m for m in load_members(cfg) if m.get("tier") == tier]


def resident_of(cfg) -> dict:
    """告警正文写的必须是**住户**，不是收件人。

    这条曾经写错：文案里填的是收件人姓名，于是"张桂芳（保姆）跌倒了"发给保姆本人。
    收件人只该出现在末尾的"收件人："一行。
    """
    rs = members_of_tier(cfg, "resident")
    return rs[0] if rs else {}


# --------------------------------------------------------------------------
# 文案渲染
# --------------------------------------------------------------------------
def _criteria(ev) -> str:
    """把判据写成人能看懂的一行。缺字段就跳过，不编数字。

    2026-12-01 实测修正（BUG-066 / BUG-068）。原来这里三个判据全在说假话：

    - `trunk_deg = -1` 是端侧"关键点没算出姿态"的哨兵值（`ai_mix.py:1148`），
      不是角度。旧代码只判 `is not None`，于是家属会看到「躯干 -1°」。
      实测 215 条 confirmed 里 79.5% 是 -1。
    - `leg_ext` 端侧长期硬编码 `0`（`ai_mix.py:1150`），判据③从没实现过。
      旧代码渲染成「下肢伸展 0.00」——拿一条不存在的判据给告警背书。
    - `frames` 发的是 `FALL_EVERY`（falldown **检测间隔**，当前 2），
      不是"连续判定帧数"。全库 957 条 fall 里 882 条都是 2。
      旧代码渲染成「连续 2 帧」，是凭空的持续性证据——家属和模型都会被骗。

    `frames` 先不渲染：等端侧发出真实的连续计数再启用，否则宁可少一行也不编一行。
    """
    bits = []
    tr = ev.get("trunk_deg")
    if isinstance(tr, (int, float)) and tr >= 0:
        bits.append("躯干 %.0f°" % float(tr))
    le = ev.get("leg_ext")
    if isinstance(le, (int, float)) and le > 0:
        bits.append("下肢伸展 %.2f" % float(le))
    return "、".join(bits) if bits else "（端侧未上传细分判据）"


def render(pb, alert, ev, member, profile, cfg) -> str:
    tpl = pb["template"] or "【FallCare】{level_name}\n{name} {time}\n{type_cn} {score}"
    # BUG-062（2026-11-16 实测）：这里原来写 `ev.get("ts") or db.now_ms()`，
    # 但 events.ts 是**端侧开机计时（相对毫秒）**，不是 Unix 时间戳。
    # 家属收到的微信/短信正文因此全是「时间：1970-01-01 08:04:35」——
    # 实测 ev1264 ts=275892（开机 276s）→ 1970-01-01 08:04:35.892，一模一样。
    # 通知是发给真人的，时间必须用主机收到时刻 received_at；缺失才退到当前时间。
    ts = (ev.get("received_at") or db.now_ms()) / 1000
    resident = resident_of(cfg)
    name = resident.get("name") or profile.get("name") or "住户"
    age = resident.get("age") or profile.get("age")
    alone = resident.get("alone") or profile.get("alone")
    score = ev.get("score")
    link = "http://%s:%d/#event-%s" % (
        getattr(cfg, "host", "127.0.0.1"), getattr(cfg, "port", 8787), ev.get("id"))
    vals = {
        "level_name": LEVEL_CN.get(int(alert["level"] or 0), "L?"),
        "name": name,
        "age": ("%d 岁" % age) if isinstance(age, (int, float)) else "年龄未录入",
        "alone": alone or "居住情况未录入",
        "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
        "type_cn": TYPE_CN.get(ev.get("type"), ev.get("type") or "未知事件"),
        "score": ("%.2f" % float(score)) if score is not None else "—",
        "criteria": _criteria(ev),
        "action": (alert.get("reason") or "").strip() or "转人工确认",
        "reason": (alert.get("reason") or "").strip() or "见判据",
        "link": link,
    }
    try:
        return tpl.format(**vals)
    except Exception:
        # 模板里写了不存在的占位符也不能把告警憋死在半路
        return "【FallCare】%s %s %s %.2f" % (
            vals["level_name"], name, vals["type_cn"],
            float(score or 0.0))


# --------------------------------------------------------------------------
# 投递
# --------------------------------------------------------------------------
def _recipient_line(member: dict, tier: str) -> str:
    return "\n收件人：%s（%s）" % ((member or {}).get("name") or "—",
                                 TIER_CN.get(tier, tier))


def _send_one(conn, cfg, alert_id: int, pb, tier: str, member: dict,
              text: str, escalated_from: int = None) -> list:
    """对一个收件人的所有通道各投一次，每条都写 deliveries。"""
    out = []
    body = text + _recipient_line(member, tier)
    deadline = db.now_ms() + int(pb["escalate_after_s"]) * 1000
    for ch in (member.get("channels") or [{"type": "console", "target": "local"}]):
        target = str(ch.get("target"))
        # 环境变量覆盖：本地演练用 sink，现场换成真群机器人，只改 .env 不改代码
        if ch.get("type") == "webhook" and getattr(cfg, "webhook_url", ""):
            target = cfg.webhook_url
        did = db.add_delivery(
            conn, alert_id=alert_id, tier=tier, channel=ch.get("type"),
            target=target[:200], payload=body[:2000],
            playbook_id=pb["id"], member_id=member.get("id"),
            status="queued", deadline_at=deadline, escalated_from=escalated_from)
        ok, err, ms = notify.send(ch.get("type"), target, body, cfg)
        # BUG-064：成功态按通道区分。weixin 走网关，只拿到 messageId，无法证明送达，
        # 只能记 submitted；webhook/console 对端真有回应，记 sent。
        # 升级巡视（db.due_escalations）两种都算"已通知"，否则微信那条永远升不上去。
        st = notify.success_status(ch.get("type"))
        if ok:
            db.mark_delivery(conn, did, st, sent_at=db.now_ms())
        else:
            db.mark_delivery(conn, did, "failed", error=err)
        out.append({"delivery_id": did, "tier": tier, "member": member.get("name"),
                    "channel": ch.get("type"), "ok": ok, "error": err,
                    "latency_ms": ms, "status": st if ok else "failed"})
    return out


def dispatch(conn, cfg, alert_id: int, force: bool = False,
             ignore_defer: bool = False, only_missing: bool = False) -> dict:
    """主入口：一条告警该通知谁、发什么、发没发出去。

    幂等：同一 alert 已经有投递记录就直接返回，不重复轰炸（除非 force=True）。

    ignore_defer：sweep 到期补发时传 True。正常调用一律 False——躺家具信号的 L1
    靠这个闸挡住，否则延迟机制等于没写。

    only_missing：只投还没有投过的层级（BUG-069）。合并把级别从 L1 抬到 L2 时，
    L1 已经投过 child 了，但 livein/village 一次都没投——只补缺的，不重复打扰
    已经收到过的人。
    """
    t0 = time.time()
    alert = conn.execute("SELECT * FROM alerts WHERE id=?", (alert_id,)).fetchone()
    if alert is None:
        return {"ok": False, "error": "告警不存在", "alert_id": alert_id}

    if not ignore_defer:
        du = alert["deferred_until"]
        if du and int(du) > db.now_ms():
            return {"ok": True, "skipped": "躺家具信号·延迟中，未到期不推送",
                    "alert_id": alert_id, "defer_until": int(du),
                    "remain_s": int((int(du) - db.now_ms()) / 1000)}

    done_tiers = set()
    if only_missing:
        done_tiers = {d["tier"] for d in db.deliveries_for_alert(conn, alert_id)}

    if not force and not only_missing:
        old = db.deliveries_for_alert(conn, alert_id)
        if old:
            return {"ok": True, "skipped": "该告警已投递过", "alert_id": alert_id,
                    "deliveries": [dict(r) for r in old]}

    ev_row = conn.execute("SELECT * FROM events WHERE id=?", (alert["event_id"],)).fetchone()
    ev = dict(ev_row) if ev_row else {}
    level = int(alert["level"] or 0)
    pb = db.pick_playbook(conn, ev.get("type"), ev.get("stage"), level)
    if pb is None:
        return {"ok": False, "error": "没有匹配的预案（playbooks 表为空？）",
                "alert_id": alert_id}

    tiers = json.loads(pb["recipients"] or '["child"]')
    if only_missing and tiers:
        # 抬级补发只补第一层。L2 的 recipients[0] 是 livein（同住老人），
        # 这是「级别升了、最该先知道的人却没收到」的唯一场景。
        # 不能把三层一次性发完——village（村委会）必须等 ack 超时逐级升级，
        # 否则一次躺沙发会让村委会在 30 秒内收到通知。
        tiers = tiers[:1]
    profile = load_profile(cfg)
    sent, attempted = [], []
    for tier in tiers:
        if only_missing and tier in done_tiers:
            attempted.append({"tier": tier, "skipped": "该层级已投递过，不重复打扰"})
            continue
        people = members_of_tier(cfg, tier)
        if not people:
            attempted.append({"tier": tier, "skipped": "该层级没有联系人"})
            continue
        for m in people:
            text = render(pb, dict(alert), ev, m, profile, cfg)
            res = _send_one(conn, cfg, alert_id, pb, tier, m, text)
            sent.extend(res)
        break          # 只投第一层有人的人，剩下的交给 ack 超时升级

    ok_any = any(r["ok"] for r in sent)
    return {
        "ok": ok_any, "alert_id": alert_id, "playbook": pb["id"],
        "playbook_name": pb["name"], "tiers_planned": tiers,
        "deliveries": sent, "skipped_tiers": attempted,
        "sent_count": sum(1 for r in sent if r["ok"]),
        "failed_count": sum(1 for r in sent if not r["ok"]),
        "latency_ms": int((time.time() - t0) * 1000),
    }


def _next_tier(cfg, pb, current_tier: str):
    tiers = pb["recipients"] if isinstance(pb["recipients"], list) else json.loads(pb["recipients"] or "[]")
    if current_tier not in tiers:
        return None
    i = tiers.index(current_tier)
    for t in tiers[i + 1:]:
        if members_of_tier(cfg, t):
            return t
    return None


def escalate(conn, cfg, delivery) -> dict:
    """把一条超时未 ack 的投递升级到下一层级。"""
    alert = conn.execute("SELECT * FROM alerts WHERE id=?",
                         (delivery["alert_id"],)).fetchone()
    if alert is None:
        return {"ok": False, "error": "告警已不存在"}
    if alert["ack_at"]:
        return {"ok": True, "skipped": "已 ack"}

    pb_row = conn.execute("SELECT * FROM playbooks WHERE id=?",
                          (delivery["playbook_id"],)).fetchone()
    if pb_row is None:
        return {"ok": False, "error": "预案已删除"}
    pb = dict(pb_row)
    pb["recipients"] = json.loads(pb_row["recipients"] or "[]")

    nxt = _next_tier(cfg, pb, delivery["tier"])
    if nxt is None:
        # 已到最高层级：把 deadline 清空，避免每轮 sweep 反复捞到这一条
        conn.execute(
            "UPDATE deliveries SET deadline_at=NULL, error=COALESCE(error,'') || "
            "'｜已到最高层级，无人确认' WHERE id=?", (delivery["id"],))
        conn.commit()
        return {"ok": False, "exhausted": True,
                "error": "已到最高层级（%s），无人确认" % TIER_CN.get(delivery["tier"])}

    ev = conn.execute("SELECT * FROM events WHERE id=?", (alert["event_id"],)).fetchone()
    evd = dict(ev) if ev else {}
    profile = load_profile(cfg)
    out = []
    for m in members_of_tier(cfg, nxt):
        text = render(pb, dict(alert), evd, m, profile, cfg)
        out.extend(_send_one(conn, cfg, alert["id"], pb, nxt, m, text,
                             escalated_from=delivery["id"]))
    # 升级完成后把原投递的 deadline 清掉，避免重复派生
    conn.execute("UPDATE deliveries SET deadline_at=NULL WHERE id=?", (delivery["id"],))
    conn.commit()
    return {"ok": any(r["ok"] for r in out), "from_tier": delivery["tier"],
            "to_tier": nxt, "deliveries": out}


def sweep(conn, cfg) -> list:
    """扫一遍到期未确认的投递并逐条升级，顺带补发到期的延迟告警。

    顺序不能反：先补发延迟的，再处理升级。延迟的那条一旦发出就开始算 ack 超时，
    同一轮里就应该能看到它；反过来做的话它要等到下一个 5 秒周期才被纳入升级。
    """
    out = []
    for a in db.due_deferred_alerts(conn):
        try:
            r = dispatch(conn, cfg, int(a["id"]), ignore_defer=True)
            r["deferred_release"] = True
            out.append(r)
        except Exception as e:
            out.append({"ok": False, "alert_id": a.get("id"),
                        "error": "%s: %s" % (type(e).__name__, e)})
    for d in db.overdue_deliveries(conn):
        try:
            out.append(escalate(conn, cfg, d))
        except Exception as e:
            out.append({"ok": False, "error": "%s: %s" % (type(e).__name__, e),
                        "delivery_id": d["id"]})
    return out


_watcher_started = False


def start_watcher(cfg, interval: float = 5.0):
    """后台线程：每 interval 秒扫一次超时未 ack 的投递并升级。

    线程自己开一条 sqlite 连接（WAL 模式下多连接并发安全），
    避免和 HTTP 线程抢同一个连接对象。
    """
    global _watcher_started
    if _watcher_started:
        return None
    _watcher_started = True

    def loop():
        while True:
            try:
                time.sleep(interval)
                conn = db.open_db(cfg.db_path)
                try:
                    acts = sweep(conn, cfg)
                    for a in acts:
                        if a.get("deferred_release"):
                            print("[dispatch] 延迟告警补发：alert#%s sent=%s"
                                  % (a.get("alert_id"), a.get("sent_count")), flush=True)
                        elif a.get("escalated_from") or a.get("to_tier"):
                            print("[dispatch] 升级：%s" % json.dumps(a, ensure_ascii=False)[:200],
                                  flush=True)
                finally:
                    conn.close()
            except Exception as e:
                print("[dispatch] watcher 异常：%s" % e, flush=True)

    th = threading.Thread(target=loop, name="dispatch-watcher", daemon=True)
    th.start()
    return th
