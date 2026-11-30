#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
api.py —— FallCare 主机侧服务：REST + WebSocket + 单页看板

它是什么
--------
这是整台"主机"的门面。三件事：
  1. 把串口收包线程（SerialBridge）拉起来，收到的每条事件推进数据库；
  2. 对外提供 REST 给看板/小程序查历史、看详情、触发视觉复核；
  3. 提供一条 WebSocket，把新事件在 200ms 内推给所有在线页面。

为什么 WebSocket 的推送要跨线程绕一圈
--------------------------------------
收包跑在 threading.Thread 里，而 asyncio 的事件循环只认自己的线程。
直接在收包线程里 `queue.put_nowait` 到 asyncio.Queue 上会炸（或静默丢消息）。
所以统一走 `loop.call_soon_threadsafe(...)` 把"派发"这个动作递给事件循环线程，
再由循环线程去 fanout 给每个 WebSocket 的私有队列。这条路径在无板子的回放模式下
走的是同一份代码，不会出现"演示能用、真机就丢帧"的分叉。

用法
----
    python -m server.api                      # 自动找串口，找不到就空转等插线
    python -m server.api --no-serial           # 只起 HTTP，纯回放/演示
    python -m server.api --port 8787 --open    # 起完自动打开看板
    python -m server.api --inject-demo         # 每 3 秒伪造一条事件，用来验看板
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               Response, StreamingResponse)
from fastapi.staticfiles import StaticFiles

from . import camera, config, db, review

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"

STATE = {
    "cfg": None,
    "conn": None,
    "bridge": None,
    "camera": None,
    "boot_at": time.time(),
    "demo_stop": None,
}


def cfg():
    if STATE["cfg"] is None:
        STATE["cfg"] = config.load()
        STATE["cfg"].ensure_dirs()
    return STATE["cfg"]


def conn():
    if STATE["conn"] is None:
        STATE["conn"] = db.open_db(cfg().db_path)
    return STATE["conn"]


# ==========================================================================
# 广播中心
# ==========================================================================
class Hub:
    """极简发布订阅。收包线程 → 事件循环 → 所有 WebSocket。"""

    def __init__(self) -> None:
        self.subs: set = set()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.last: list = []          # 最近 N 条，供新连上的页面立刻补齐

    # --- 任意线程都可调用 ---
    def publish(self, msg: dict) -> None:
        if self.loop is None or self.loop.is_closed():
            return
        try:
            self.loop.call_soon_threadsafe(self._fanout, msg)
        except RuntimeError:
            pass

    def _fanout(self, msg: dict) -> None:
        self.last.append(msg)
        if len(self.last) > 40:
            del self.last[: len(self.last) - 40]
        for q in list(self.subs):
            if q.full():                       # 慢客户端丢旧的，绝不阻塞收包
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(msg)
            except Exception:
                pass


hub = Hub()


# ==========================================================================
# 生命周期
# ==========================================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    hub.loop = asyncio.get_running_loop()
    c = cfg()
    c.ensure_dirs()

    # 摄像头汇聚点先建起来：桥接线程一开就会往里灌帧，不能等它先跑再建
    if c.camera_enabled:
        STATE["camera"] = camera.CameraHub(
            c.thumbs_dir, stale_after=c.camera_stale_after)
        print("[api] 摄像头汇聚已就绪（断流判定 %.1fs）" % c.camera_stale_after)

    if not STATE.get("no_serial"):
        from .serial_bridge import SerialBridge
        br = SerialBridge(c, conn(), verbose=True, camera_hub=STATE["camera"])
        br.on_event = _on_event_publish      # 重连后 SerialBridge 会自动转挂到新 Receiver
        STATE["bridge"] = br
        br.start()

    if STATE.get("demo_stop") is not None:
        threading.Thread(target=_demo_loop, daemon=True).start()

    # 预案灌库 + 超时升级的后台巡视（T-803）
    try:
        from . import dispatch
        n = dispatch.ensure_playbooks(conn(), c)
        if c.dispatch_enabled:
            dispatch.start_watcher(c, interval=getattr(c, "escalate_interval_s", 5.0))
            print("[api] 预案 %d 条已装载；投递升级巡视已启动（每 %.0fs）"
                  % (n, getattr(c, "escalate_interval_s", 5.0)))
        else:
            print("[api] 预案 %d 条已装载；投递已关闭（FALLCARE_DISPATCH=0）" % n)
    except Exception as e:
        print("[api] 投递模块装载失败（不影响收包与入库）：%s: %s"
              % (type(e).__name__, str(e)[:160]))

    # 日报定时任务（T-806）：每天 08:00 生成前一天。挂了也不影响服务，只是没日报。
    if getattr(c, "report_enabled", True):
        try:
            from . import report
            report.schedule_daily(conn(), c, hour=getattr(c, "report_hour", 8))
            print("[api] 日报定时任务已挂（每天 %02d:00）" % getattr(c, "report_hour", 8))
        except Exception as e:
            print("[api] 日报定时任务装载失败：%s: %s" % (type(e).__name__, str(e)[:160]))

    print("[api] 就绪 http://%s:%d  串口=%s"
          % (c.host, c.port, "关闭" if STATE.get("no_serial") else (c.serial_port or "自动")))
    yield

    br = STATE.get("bridge")
    if br:
        br.stop()
    if STATE["conn"]:
        STATE["conn"].close()
        STATE["conn"] = None


def _on_event_publish(evt: dict) -> None:
    """收包线程里跑，所以只能走 hub.publish 转发，不能直接碰 asyncio 对象。"""
    data = dict(evt)
    hub.publish({"kind": "event", "data": data, "at": db.now_ms()})
    hub.publish({"kind": "stats", "data": db.stats(conn())})

    # 事件钉帧：把出事前后几秒的画面留在磁盘上（方案 §5.5 第②步）。
    # 这一步只入内存环形缓冲、开线程写盘，不阻塞串口——串口那边每秒五帧，
    # 在这儿等两秒就是把 UART 读缓冲撑爆。
    eid = data.get("event_id")
    cam = STATE.get("camera")
    if eid and cam is not None:
        cam.capture_event(int(eid), on_done=_on_event_frames,
                          stage=str(data.get("stage") or ""))


def _on_event_frames(event_id: int, names: list, thumb_name: str,
                     thumb_body: bytes, rel_ts: list = None) -> None:
    """钉帧线程回调：把帧名单和缩略图写回事件行。

    缩略图有了，triage 里的视觉复核才真的能跑起来——之前 thumb_path 恒为 None，
    inspect_image 每次都只能回"该事件没有截图"，那条链路其实一次都没通过。
    rel_ts 是每帧相对事件时刻的秒数，多帧复核靠它告诉模型先后顺序。
    """
    try:
        db.attach_frames(conn(), event_id, names, thumb_name, len(thumb_body), rel_ts)
        hub.publish({"kind": "stats", "data": db.stats(conn())})
    except Exception as e:
        print("[EVFRM] 事件 %s 回写失败：%s" % (event_id, e))


def _demo_loop() -> None:
    """无板子时伪造事件，专治"看板一片空白以为坏了"。"""
    types = [("fall", "confirmed", 0.91), ("fall", "suspected", 0.67),
             ("sit", "info", 0.44), ("presence", "info", 0.97), ("noise", "info", 0.12)]
    seq = 90000
    while STATE.get("demo_stop") is not None and not STATE["demo_stop"].is_set():
        seq += 1
        t, stage, score = random.choice(types)
        evt = {
            "seq": seq, "dev": "DEMO", "ts": int(time.time() * 1000),
            "type": t, "stage": stage, "score": round(score + random.uniform(-.04, .04), 3),
            "ev": {"p_fall": round(random.uniform(.2, .95), 3),
                   "trunk_deg": round(random.uniform(0, 85), 1),
                   "head_below_hip": 1 if t == "fall" else 0,
                   "frames": random.choice([3, 8, 15, 22])},
            "bbox": [80, 60, 160, 200], "track": random.randint(1, 3),
            "thumb": 1200,
        }
        ok, eid = db.insert_event(conn(), _demo_session(), evt, source="demo")
        if ok:
            evt["event_id"] = eid
            hub.publish({"kind": "event", "data": evt, "at": db.now_ms()})
            hub.publish({"kind": "stats", "data": db.stats(conn())})
        time.sleep(3.0)


_DEMO_SID = {"v": None}


def _demo_session() -> int:
    if _DEMO_SID["v"] is None:
        _DEMO_SID["v"] = db.start_session(conn(), "DEMO", 0, "demo")
    return _DEMO_SID["v"]


app = FastAPI(title="FallCare 家庭看护主机", version="0.3.0", lifespan=lifespan)


# ==========================================================================
# 基础
# ==========================================================================
def _rows(rs) -> list:
    return [dict(r) for r in rs]


def _slim(d: dict) -> dict:
    """列表页不返回 raw 全文，省带宽。"""
    d = dict(d)
    raw = d.pop("raw", None)
    if raw:
        try:
            j = json.loads(raw)
            d["ev"] = j.get("ev")
            d["bbox"] = j.get("bbox")
        except Exception:
            pass
    d["thumb_url"] = ("/api/events/%s/thumb" % d["id"]) if d.get("thumb_path") else None

    # 事件钉帧（方案 §5.5 第②步）：出事前后那几秒的画面名单。
    # 给现成的 URL，前端不用自己拼路径——小程序那边拼错一次就白屏一次。
    fj = d.pop("frames_json", None)
    names = []
    if fj:
        try:
            names = json.loads(fj) or []
        except Exception:
            names = []
    d["frames_n"] = len(names)
    d["frames"] = names
    d["frame_urls"] = ["/api/events/%s/frame/%d" % (d["id"], i)
                       for i in range(len(names))]
    return d


@app.get("/api/health")
def health():
    br = STATE.get("bridge")
    return {
        "ok": True,
        "uptime_s": int(time.time() - STATE["boot_at"]),
        "serial": br.status() if br else {"state": "disabled"},
        "db": str(cfg().db_path),
    }


@app.get("/api/config")
def get_config():
    c = cfg()
    return {
        "model": c.llm_model,
        "score_high": c.score_high,
        "score_mid": c.score_mid,
        "baud": c.serial_baud,
        "merge_window_s": c.merge_window_s,
        "api_key_set": bool(c.api_key),
    }


@app.get("/api/stats")
def stats():
    return db.stats(conn())


@app.get("/api/reports")
def reports_list(period: str = Query(None, description="day / month，空为全部"),
                 limit: int = Query(10, ge=1, le=100)):
    """报表列表。只给摘要和校验状态，不给全量指标——列表页不需要那么多字。"""
    rows = db.list_reports(conn(), period=period, limit=limit)
    return {"count": len(rows), "items": rows}


@app.get("/api/reports/latest")
def reports_latest(period: str = Query("day")):
    """最新一份。没有就 404，让调用方自己决定要不要生成，不偷偷生成。"""
    r = db.get_report(conn(), period=period)
    if r is None:
        raise HTTPException(404, "还没有 %s 报表，先 POST /api/reports/generate" % period)
    return r


@app.post("/api/reports/generate")
def reports_generate(period: str = Query("day", pattern="^(day|month)$"),
                     date: str = Query(None, description="YYYY-MM-DD，默认昨天"),
                     force: bool = False,
                     use_llm: bool = True):
    """手动生成一份。演示时点这个，不用等早上 08:00。

    use_llm=false 走纯模板，断网也能出数——这条是兜底路径，不是残废版本。
    """
    from . import report as report_mod
    day = None
    if date:
        try:
            day = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(400, "date 格式应为 YYYY-MM-DD")
    try:
        return report_mod.generate(conn(), cfg(), period=period, day=day,
                                   use_llm=use_llm, force=force)
    except Exception as e:
        raise HTTPException(500, "生成失败 %s: %s" % (type(e).__name__, e))


@app.get("/api/reports/{report_id}")
def reports_one(report_id: int):
    r = db.get_report(conn(), report_id=report_id)
    if r is None:
        raise HTTPException(404, "报表不存在")
    return r


@app.get("/api/sessions")
def sessions(limit: int = Query(20, ge=1, le=100)):
    return _rows(conn().execute(
        "SELECT * FROM sessions ORDER BY id DESC LIMIT ?", (limit,)).fetchall())


# ==========================================================================
# 事件
# ==========================================================================
@app.get("/api/events")
def list_events(
    type: str | None = None,
    stage: str | None = None,
    session_id: int | None = None,
    since_min: int | None = Query(None, ge=1, le=60 * 24 * 30),
    limit: int = Query(50, ge=1, le=500),
):
    from_ts = None
    if since_min:
        from_ts = db.now_ms() - since_min * 60_000
    rs = db.query_events(conn(), type_=type, stage=stage, from_ts=from_ts,
                         session_id=session_id, limit=limit)
    return [_slim(dict(r)) for r in rs]


@app.get("/api/events/{event_id}")
def get_event(event_id: int):
    r = conn().execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    if r is None:
        raise HTTPException(404, "事件不存在")
    d = _slim(dict(r))
    v = db.get_verdict(conn(), event_id)
    d["verdict"] = dict(v) if v else None
    return d


@app.get("/api/events/{event_id}/frame/{idx}")
def get_event_frame(event_id: int, idx: int):
    """取事件钉帧的第 idx 张。家属在小程序里回放的就是这一串。"""
    r = conn().execute("SELECT frames_json FROM events WHERE id=?",
                       (event_id,)).fetchone()
    if r is None or not r["frames_json"]:
        raise HTTPException(404, "该事件没有钉帧")
    try:
        names = json.loads(r["frames_json"]) or []
    except Exception:
        raise HTTPException(404, "钉帧记录损坏")
    if idx < 0 or idx >= len(names):
        raise HTTPException(404, "帧序号越界")
    p = cfg().thumbs_dir / Path(names[idx]).name    # 只认文件名，杜绝 ../ 穿越
    if not p.exists():
        raise HTTPException(404, "帧文件缺失")
    return FileResponse(str(p), media_type="image/jpeg")


@app.get("/api/events/{event_id}/thumb")
def get_thumb(event_id: int):
    r = conn().execute("SELECT thumb_path FROM events WHERE id=?", (event_id,)).fetchone()
    if r is None or not r["thumb_path"]:
        raise HTTPException(404, "没有缩略图")
    # 只认文件名，杜绝 ../ 穿越
    p = cfg().thumbs_dir / Path(r["thumb_path"]).name
    if not p.exists():
        raise HTTPException(404, "缩略图文件缺失")
    return FileResponse(str(p), media_type="image/jpeg")


# ==========================================================================
# 摄像头（端侧 GC2093 -> UART4 -> 这里）
# ==========================================================================
def _cam():
    hub = STATE.get("camera")
    if hub is None:
        raise HTTPException(503, "摄像头未启用（FALLCARE_CAMERA=0）")
    return hub


@app.get("/api/camera/status")
def camera_status():
    """画面到底还活着没有，看这里。live=false 就说明断流了，别拿旧帧骗自己。"""
    hub = STATE.get("camera")
    if hub is None:
        return {"enabled": False}
    return {"enabled": True, **hub.status()}


@app.get("/api/camera/latest.jpg")
def camera_latest(max_age: float = Query(None, description="允许的最大帧龄，秒")):
    """最新一帧。断流时返回 503 而不是一张过期的图。

    2026-11-16：端侧改成按需推流。这个接口被人请求，就等于"有人要看画面"，
    于是顺手把推流打开；板子从收到 LIVE1 到吐出第一帧大约 0.3~1 秒，
    这期间的请求会拿到 503，前端重试即可（`web/replay.html` 已按这个逻辑写）。
    """
    hub = _cam()
    hub.note_viewer()
    jpeg = hub.latest(max_age=max_age)
    if jpeg is None:
        # 冷启动：家属于是刚点开，画面还没来。主动把推流推上去，让下一轮请求有帧。
        hub.set_live(True)
        raise HTTPException(503, "画面正在唤醒（已请求端侧开始推流，请稍后重试）")
    return Response(content=jpeg, media_type="image/jpeg",
                    headers={"Cache-Control": "no-store, no-cache, must-revalidate",
                             "Pragma": "no-cache"})


@app.get("/api/camera/live")
def camera_live(on: int = Query(1, description="1=开始推流，0=停止"),
                wait: float = Query(3.0, description="开流时最多等多久拿到首帧，秒")):
    """家属点开/关闭实时画面。

    on=1 会下发 LIVE1 并**等首帧**再返回，前端拿到 200 就可以直接 <image src>，
    不用自己写重试。等不到也返回 200 但 ok=false，前端据此显示"唤醒中"。
    on=0 下发 LIVE0，板子下一帧起就不再推，UART 的 150 ms/帧立刻还给推理。

    注意：前端异常退出（杀进程、断网、锁屏）不会调 on=0。
    真正兜底的是 CameraHub 里那个守护线程——8 秒没人请求就自动关。
    """
    hub = _cam()
    if on:
        hub.note_viewer()
        hub.set_live(True, force=True)
        deadline = time.time() + max(0.0, float(wait))
        while time.time() < deadline:
            jpeg = hub.latest(max_age=1.5)
            if jpeg is not None:
                return {"ok": True, "stream_on": True,
                        "bytes": len(jpeg), "fps": hub.status()["fps"]}
            time.sleep(0.15)
        return {"ok": False, "stream_on": True,
                "note": "已下发推流指令，但 %.1fs 内没有收到帧" % wait}
    hub.set_live(False, force=True)
    return {"ok": True, "stream_on": False}


@app.get("/api/camera/stream")
def camera_stream():
    """MJPEG 连续流。浏览器里 <img src="/api/camera/stream"> 就能看活画面。"""
    hub = _cam()
    # 先把推流点亮再判断有没有帧：按需推流下，请求进来的这一刻板子多半还没在推，
    # 直接拿 latest() 判空会把每一个"刚点开"的请求都打成 503。
    hub.note_viewer()
    hub.set_live(True)
    if hub.latest(max_age=1.5) is None:
        deadline = time.time() + 3.0
        while time.time() < deadline and hub.latest(max_age=1.5) is None:
            time.sleep(0.15)
        if hub.latest(max_age=1.5) is None:
            raise HTTPException(503, "画面正在唤醒，请稍后重试")
    return StreamingResponse(
        camera.multipart_stream(hub, max_fps=cfg().camera_max_fps),
        media_type="multipart/x-mixed-replace; boundary=fallcareframe",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.post("/api/camera/grab")
def camera_grab(review_it: bool = Query(False, description="抓到后立刻送视觉复核"),
                ctx: str = Query("", description="复核用的判据 JSON，可空")):
    """让板子抓一张高清图存证；可选直接喂给视觉复核。

    这条路是"没有事件、但我想看一眼"的手动通道。和事件触发的复核共用
    review.review_thumb()，所以两边的判断口径不会分叉。
    """
    # 注意：局部变量不能叫 hub。模块级 hub 是 WebSocket 广播总线，
    # 一旦被摄像头对象覆盖，后面的 hub.publish() 就会 AttributeError。
    cam = _cam()
    res = cam.grab(timeout=cfg().camera_grab_timeout_s)
    if not review_it:
        return res

    # 板子没回抓拍帧时，退回最新预览帧继续复核——宁可图糊一点，也别让链路断在这
    img = None
    if res.get("ok") and res.get("path"):
        try:
            img = Path(res["path"]).read_bytes()
        except Exception:
            img = None
    if img is None:
        img = cam.latest(max_age=0)
    if img is None:
        return {**res, "review": None, "note": "没有可用图像，无法复核"}

    try:
        cctx = json.loads(ctx) if ctx else {}
    except json.JSONDecodeError:
        cctx = {"raw_ctx": ctx}

    # 复核失败（没配 key / 网络断 / 模型抽风）不该让整个抓拍 500——
    # 图已经抓到了，那是硬成果；复核只是加分项，失败要把原因原样带回去。
    try:
        r = review.review_thumb(img, ctx=cctx, cfg=cfg())
    except Exception as e:
        return {**res, "review": None,
                "note": "复核失败：%s: %s" % (type(e).__name__, e)}

    hub.publish({"kind": "verdict", "data": {"source": "camera_grab", **r}, "at": db.now_ms()})
    return {**res, "review": r}


def _event_frames(row, limit: int = 5):
    """把一条事件的钉帧读成 [(相对秒数, jpeg 字节), ...]。

    具体读盘逻辑在 review.load_event_frames —— agent 的 inspect_image 也用同一份，
    两处口径必须一致，否则同一个事件在接口里判 A、在 Agent 里判 B。
    """
    try:
        names = json.loads(row["frames_json"] or "[]")
    except (json.JSONDecodeError, TypeError, IndexError):
        return []
    try:
        ts = json.loads(row["frames_ts"] or "[]") if "frames_ts" in row.keys() else []
    except (json.JSONDecodeError, TypeError):
        ts = []
    return review.load_event_frames(names, ts, cfg().thumbs_dir, limit=limit)


@app.post("/api/events/{event_id}/review")
def do_review(event_id: int, force: bool = False, multi: bool = True):
    """对单条事件做视觉复核。已复核过且未 force 的直接返回旧结论，省钱。

    multi=True（默认）时，只要钉到了 2 帧以上就送多帧——单看一张定帧，
    "躺在地上"和"蹲着捡东西"在 5 fps 的低清画面里几乎无法区分；
    连起来看才有"高度逐帧下移"这个可判据。
    """
    r = conn().execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    if r is None:
        raise HTTPException(404, "事件不存在")
    if not force:
        old = db.get_verdict(conn(), event_id)
        if old:
            return {"cached": True, **dict(old)}

    ctx = {
        "type": r["type"], "stage": r["stage"], "score": r["score"],
        "p_fall": r["p_fall"], "trunk_deg": r["trunk_deg"],
        "head_below_hip": r["head_below_hip"], "frames": r["frames"],
    }

    kind = "text-only"
    if multi:
        frames = _event_frames(r)
        if len(frames) >= 2:
            res = review.review_frames(frames, ctx=ctx, cfg=cfg())
            kind = "vision-multi"
        elif frames:
            res = review.review_thumb(frames[0][1], ctx=ctx, cfg=cfg())
            kind = "vision"
        else:
            res = review.review_text_only(ctx, cfg=cfg())
    else:
        img = None
        if r["thumb_path"]:
            p = cfg().thumbs_dir / Path(r["thumb_path"]).name
            if p.exists():
                img = p.read_bytes()
        if img:
            res = review.review_thumb(img, ctx=ctx, cfg=cfg())
            kind = "vision"
        else:
            res = review.review_text_only(ctx, cfg=cfg())

    db.add_verdict(conn(), event_id, kind if not res.get("error") else kind + "-error",
                   res.get("model", cfg().llm_model), res.get("verdict", "unclear"),
                   float(res.get("confidence", 0)), int(res.get("latency_ms", 0)),
                   json.dumps(res, ensure_ascii=False))
    hub.publish({"kind": "verdict", "data": {"event_id": event_id, **res}, "at": db.now_ms()})
    return {"cached": False, "event_id": event_id, "review_kind": kind, **res}


@app.post("/api/events/inject")
def inject(type: str = "fall", stage: str = "confirmed", score: float = 0.9,
           with_thumb: bool = False):
    """手工塞一条事件。没有板子时用来验看板/验告警链路。"""
    sid = _demo_session()
    evt = {
        "seq": int(time.time() * 1000) % 10_000_000,
        "dev": "MANUAL", "ts": db.now_ms(), "type": type, "stage": stage,
        "score": score,
        "ev": {"p_fall": score, "trunk_deg": 62.0 if type == "fall" else 8.0,
               "head_below_hip": 1 if type == "fall" else 0, "frames": 15},
        "bbox": [80, 60, 160, 200], "track": 1,
    }
    ok, eid = db.insert_event(conn(), sid, evt, source="manual")
    if not ok:
        raise HTTPException(409, "seq 冲突，稍后再试")
    evt["event_id"] = eid
    if with_thumb:
        p = ROOT / "data" / "_smoke" / "fall_320x240.jpg"
        if p.exists():
            body = p.read_bytes()
            name = "%d_%d.jpg" % (sid, evt["seq"])
            (cfg().thumbs_dir / name).write_bytes(body)
            db.attach_thumb(conn(), eid, name, len(body))
    hub.publish({"kind": "event", "data": evt, "at": db.now_ms()})
    # 注入也要走钉帧，否则"没有板子时验看板"这条路永远看不到前后帧回放。
    if STATE.get("camera") is not None:
        STATE["camera"].capture_event(eid, on_done=_on_event_frames,
                                     stage=str(evt.get("stage") or ""))
    return {"event_id": eid, "seq": evt["seq"]}


# ==========================================================================
# 告警
# ==========================================================================
@app.get("/api/alerts")
def list_alerts(limit: int = Query(20, ge=1, le=200)):
    return _rows(db.recent_alerts(conn(), limit))


@app.get("/api/alerts/{alert_id}")
def get_alert(alert_id: int):
    """单条告警。

    详情页以前是拿 /api/alerts?limit=100 回来再 find，一旦告警超过 100 条，
    点进去就报"这条告警不存在"——接口不缺的时候没人发现，缺了就很难解释。
    """
    row = db.get_alert(conn(), alert_id)
    if not row:
        raise HTTPException(404, "告警不存在")
    return dict(row)


@app.post("/api/alerts/{alert_id}/ack")
def ack_alert(alert_id: int):
    """确认告警。必须同时把该告警下的投递标成 acked，否则升级巡视会继续升级。"""
    n = db.ack_alert(conn(), alert_id)
    if n == 0:
        raise HTTPException(404, "告警不存在或已确认")
    rows = [dict(r) for r in db.deliveries_for_alert(conn(), alert_id)]
    hub.publish({"kind": "alert_ack", "data": {"id": alert_id}, "at": db.now_ms()})
    return {"ok": True, "id": alert_id,
            "deliveries_acked": sum(1 for r in rows if r["status"] == "acked")}


@app.post("/api/alerts/{alert_id}/false-alarm")
def false_alarm(alert_id: int, note: str = Query("", max_length=200)):
    """标记误报（T-805 第 3 层）。

    为什么这个按钮比多加十个阈值都重要：老师问的是"识别错了怎么办"。
    系统的回答不应该是"我的模型很准"，而是"你可以告诉我它错了，我记下来，
    并且这段时间不再拿同一类事烦你"。
    """
    n = db.mark_false_alarm(conn(), alert_id, note)
    if n == 0:
        raise HTTPException(404, "告警不存在")
    row = conn().execute("SELECT * FROM alerts WHERE id=?", (alert_id,)).fetchone()
    sup = int(getattr(cfg(), "false_alarm_suppress_s", 600))
    hub.publish({"kind": "alert_false_alarm", "data": {"id": alert_id}, "at": db.now_ms()})
    try:
        stat = [dict(r) for r in db.false_alarm_stats(conn(), 30)]
    except Exception:
        stat = []
    return {"ok": True, "id": alert_id, "level": row["level"] if row else None,
            "rule_id": (row["rule_id"] if row else None),
            "suppress_s": sup, "note": note,
            "recent_false_alarms": stat[:5]}


@app.get("/api/alerts/{alert_id}/deliveries")
def alert_deliveries(alert_id: int):
    """这条告警到底发给了谁、走什么通道、成没成。看板上的"通知台账"。"""
    rows = [dict(r) for r in db.deliveries_for_alert(conn(), alert_id)]
    return {"alert_id": alert_id, "count": len(rows), "items": rows}


@app.post("/api/alerts/{alert_id}/dispatch")
def alert_dispatch(alert_id: int, force: bool = Query(False)):
    """手工重投一次。演示时用得上，也是排查"为什么没发出去"的入口。"""
    try:
        from . import dispatch
        r = dispatch.dispatch(conn(), cfg(), alert_id, force=force)
    except Exception as e:
        raise HTTPException(500, "%s: %s" % (type(e).__name__, str(e)[:200]))
    return r


@app.get("/api/agent/triage/{event_id}")
def agent_triage(event_id: int):
    """走 Agent 分级处置。agent.py 依赖 langgraph，缺库时降级为规则版。"""
    try:
        from . import agent
    except Exception as e:
        return JSONResponse(
            {"ok": False, "error": "%s: %s" % (type(e).__name__, e),
             "hint": "pip install langgraph langchain-openai"},
            status_code=503)
    return agent.triage_event(conn(), cfg(), event_id)


# ==========================================================================
# WebSocket
# ==========================================================================
@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    q: asyncio.Queue = asyncio.Queue(maxsize=80)
    hub.subs.add(q)
    try:
        await ws.send_json({"kind": "hello", "data": {
            "stats": db.stats(conn()),
            "recent": [m for m in hub.last if m.get("kind") == "event"][-10:],
        }})
        while True:
            msg = await q.get()
            await ws.send_json(msg)
    except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
        pass
    finally:
        hub.subs.discard(q)


# ==========================================================================
# 页面
# ==========================================================================
if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/", response_class=HTMLResponse)
def index():
    p = WEB_DIR / "index.html"
    if not p.exists():
        return HTMLResponse("<h1>看板未生成</h1><p>缺少 web/index.html</p>", status_code=500)
    return FileResponse(str(p), media_type="text/html; charset=utf-8")


# ==========================================================================
# 启动
# ==========================================================================
def main() -> int:
    ap = argparse.ArgumentParser(description="FallCare 主机服务")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--host", default=None)
    ap.add_argument("--no-serial", action="store_true", help="不碰串口，只起 HTTP")
    ap.add_argument("--inject-demo", action="store_true", help="每 3 秒伪造一条事件")
    ap.add_argument("--open", action="store_true", help="启动后打开浏览器")
    a = ap.parse_args()

    c = cfg()
    if a.port:
        c.port = a.port
    if a.host:
        c.host = a.host
    STATE["no_serial"] = a.no_serial
    if a.inject_demo:
        STATE["demo_stop"] = threading.Event()

    import uvicorn
    url = "http://%s:%d" % (c.host, c.port)
    if a.open:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host=c.host, port=c.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
