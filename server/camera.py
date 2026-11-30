#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
camera.py —— 主机侧摄像头帧汇聚

它解决的问题
------------
板子把 GC2093 的画面压成 JPEG，通过 UART4 一路推上来。主机这侧有三拨人要用这堆帧：
  1. 网页上的实时预览（要「最新那一帧」，越快越好，允许丢中间帧）
  2. 视觉复核（要「一张能存证的图」，最好高清，宁可慢）
  3. 运维看板（要「板子还在不在推」，也就是新鲜度）

三拨人的口味完全不同，所以这里不做成一个"图片文件夹"，而是一个带状态的汇聚点：
预览帧只留最新一张（内存里，不落盘），抓拍帧才落盘存证。

为什么要有「新鲜度」这一关
--------------------------
串口拔了、板子崩了、脚本被 Ctrl-C 了——这三种情况在主机侧看起来一模一样：
没有新帧进来。如果 latest() 老老实实把最后一张图返回，网页上就会出现一张
永远不动的画面，看的人以为摄像头好着，其实已经死了。所以 latest() 默认带
最大年龄，超龄就返回 None，让上层如实显示"画面已断"。

线程模型
--------
写的人：SerialBridge 的收包线程（单线程）
读的人：HTTP 处理线程（多个）
所以一把锁 + 一个条件变量。条件变量是给 MJPEG 流用的——流不能忙等，
必须"有新帧就叫我"。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from pathlib import Path

# 端侧报"正常"超过这么久，就当上一轮异常彻底结束，旧的 onset 不再用来裁窗口。
# 取值理由：端侧躺在地上时 pose 会隔几帧丢人、st 逐级降回 0，但同一跤的后续
# 事件（uncertain / suspected）可能还要持续几十秒才报完。120 秒足够覆盖
# 一整跤（实测最长的连串事件跨度 143 秒，但中间有 confirmed 重新点亮 onset），
# 又不至于让"两小时前摔过一次"的旧下界一直生效。
ONSET_HOLD_S = 120.0


class CameraHub:
    """预览帧汇聚 + 抓拍 + 新鲜度判定。不碰串口，只吃已经解析好的帧。"""

    def __init__(self, thumbs_dir: Path, stale_after: float = 3.0,
                 fps_window: int = 24, cmd_sender=None, ring_frames: int = 200):
        """
        thumbs_dir : 抓拍帧落盘目录
        stale_after: 超过这么多秒没有新帧，就认为断流
        fps_window : 用最近多少帧估 fps（取太小抖动大，取太大反应慢）
        cmd_sender : 可调用对象，签名为 send(bytes) -> None，用来给板子发 GRAB。
                     由 SerialBridge 注入，这样本模块不需要知道串口长什么样。
        """
        self.thumbs_dir = Path(thumbs_dir)
        self.stale_after = float(stale_after)
        self.fps_window = int(fps_window)
        self.cmd_sender = cmd_sender

        self._cv = threading.Condition(threading.Lock())
        self._latest = None            # bytes，最新一帧 JPEG
        self._latest_seq = 0
        self._latest_ts = 0.0

        self._stamps = deque(maxlen=fps_window)   # 最近若干帧的到达时刻

        # 环形帧缓冲：给"事件钉帧"用（方案 §5.5 计划第②步）。
        # 为什么非要有它：EVT 到达那一刻，我们手里只有"最新一帧"，而判断一个人是
        # 摔倒、蹲下、还是自己躺到沙发上，靠的是那几秒的**过程**。只送一张定格照
        # 给大模型，等于让它看照片猜动作，猜错率必然高。
        # 200 帧 @5fps ≈ 40 秒 ≈ 1.5 MB（实测 7.4 KB/帧）。纯内存，不落盘。
        self._ring = deque(maxlen=int(ring_frames))
        self._stats = {
            "frames": 0, "bytes": 0, "snaps": 0,
            "bad": 0, "seq_gaps": 0, "dropped_bytes": 0,
        }
        self._last_seq = 0
        self._connected_at = time.time()

        # 抓拍
        self._last_snap = None         # (path, ts, bytes_len)
        self._snap_token = 0           # 每收到一张抓拍帧就 +1，等的人靠它判断"是不是新的"
        self._grab_busy = False

        # 端侧实时姿态判定（来自 HBT 心跳的 st 字段）
        #
        # 为什么要放在这儿而不是从 events 表推：端侧只在「状态跃迁」时发 EVT，
        # 恢复时一条都不发。也就是说"刚摔完爬起来"这件事在 events 表里看不见，
        # 谁去查库都会以为还在摔。HBT 是端侧每个心跳都带的当前状态，才是权威源。
        self._ai = None                # 最近一次上报的状态原文
        self._ai_ts = 0.0
        # 这一轮"非正常"从什么时候开始的墙钟时刻。0 = 当前是正常态。
        # 事件钉帧拿它当窗口下界，保证回放只含"疑似→跌倒"这段（见 set_ai_state）。
        self._ai_onset_ts = 0.0
        # BUG-059：onset 不能在 st 掉回 0 的瞬间就清空（原因见 set_ai_state）。
        # 这里记"端侧从哪一刻开始报正常"，超过 ONSET_HOLD_S 才认作这一轮真的结束，
        # 届时 onset 自然失效。够覆盖同一跤的后续事件，又不会永远挂着。
        self._ai_onset_normal_at = 0.0
        # 必须显著大于端侧心跳间隔，否则会在"下一条心跳到达前一刻"判过期，
        # 界面上「正常」每 6 秒闪一次「未知」。端侧 HBT 每 30 帧一条，
        # 4.4 fps 下 = 6.8 秒，所以这里留 12 秒（≈ 1.8 个心跳周期）。
        # 状态跃迁时端侧会当帧补发 HBT，真实变化的延迟是 0.2 秒级，不靠这个阈值。
        self.ai_stale_after = 12.0

        # ---- 按需推流（家属点开实时画面才让板子推）----
        # 端侧默认不推帧：单帧 JPEG 36 ms + UART 150~160 ms，是它最贵的一笔开销。
        # 没人看的时候让板子把这段时间还给推理，帧率立竿见影。
        # 代价是"最新帧"会变旧，所以 status() 的 live 不能再用"有没有新帧"来判断
        # 端侧死没死——那个改看串口状态和 HBT 心跳（见 api.health）。
        self._live = False             # 端侧当前是否处于常推模式
        self._live_sent = None         # 最后一次下发给板子的值，None = 还没发过
        self._last_view_ts = 0.0       # 最后一次有人看实时画面的时刻
        # 关掉页面后别立刻断流：家属可能只是切了个 App 又回来，
        # 每次重连都等 1 秒让板子重新进推流态，体验上就是"一直转圈"。
        self.viewer_hold_s = 8.0
        self._stop_guard = False
        threading.Thread(target=self._stream_guard, daemon=True,
                         name="stream-guard").start()

    # ------------------------------------------------------------------
    # 实时画面：按需开关推流
    # ------------------------------------------------------------------
    def note_viewer(self) -> None:
        """有人请求实时画面了。由 /api/camera/latest.jpg、/stream 调用。

        这里只记时间戳，真正的开关交给后台守护线程做——HTTP 请求里直接写串口
        会把请求延迟绑到 UART 上，而且并发请求会连发好几条 LIVE1。
        """
        self._last_view_ts = time.time()

    def set_live(self, on: bool, force: bool = False) -> bool:
        """给板子下发 LIVE1 / LIVE0。返回值是"这次真的发了没有"。"""
        on = bool(on)
        if not force and self._live_sent == on:
            self._live = on
            return False
        if self.cmd_sender is None:
            # 没串口也把状态记下来：串口晚点连上时守护线程会补发
            self._live = on
            return False
        try:
            self.cmd_sender(b"LIVE1\n" if on else b"LIVE0\n")
            self._live = on
            self._live_sent = on
            print("[stream] 下发 %s" % ("LIVE1（家属在看）" if on else "LIVE0（无人看，停止推流）"))
            return True
        except Exception as e:
            print("[stream] 下发失败：%s" % e)
            return False

    def _stream_guard(self) -> None:
        """每秒看一眼"还有没有人看"，没人看就把推流关掉。

        为什么不靠前端调 /live?on=0：家属直接杀进程、断网、锁屏，那个请求永远
        发不出来，板子就会一直推下去。**必须由主机自己按"最后一次看到画面的时间"
        反推**，这才是能兜住异常退出的做法。
        """
        while not self._stop_guard:
            time.sleep(1.0)
            try:
                idle = time.time() - self._last_view_ts
                want = idle <= self.viewer_hold_s
                if want != self._live_sent:
                    self.set_live(want)
            except Exception as e:
                print("[stream] guard: %s" % e)

    def stop(self) -> None:
        self._stop_guard = True
        try:
            self.set_live(False)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 喂帧：由 SerialBridge 调用
    # ------------------------------------------------------------------
    def feed_frame(self, seq: int, body: bytes) -> bool:
        """预览帧。返回 False 表示这帧不是合法 JPEG，已被拦下。"""
        if not body or body[:2] != b"\xff\xd8":
            with self._cv:
                self._stats["bad"] += 1
                self._cv.notify_all()
            return False

        now = time.time()
        with self._cv:
            # seq 不连续说明中间丢了帧。UART 不保证送达，这个数是真实丢帧率。
            if self._last_seq and seq > self._last_seq + 1:
                self._stats["seq_gaps"] += seq - self._last_seq - 1
            self._last_seq = seq

            self._latest = body
            self._latest_seq = seq
            self._latest_ts = now
            self._stamps.append(now)
            self._ring.append((now, seq, body))   # 供事件钉帧回溯，只占内存不落盘
            self._stats["frames"] += 1
            self._stats["bytes"] += len(body)
            self._cv.notify_all()
        return True

    def feed_snap(self, seq: int, body: bytes) -> Path | None:
        """抓拍帧。落盘存证，同时唤醒正在等抓拍的人。"""
        if not body or body[:2] != b"\xff\xd8":
            with self._cv:
                self._stats["bad"] += 1
            return None

        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        name = "snap_%d_%s.jpg" % (seq, time.strftime("%Y%m%d_%H%M%S"))
        path = self.thumbs_dir / name
        path.write_bytes(body)

        with self._cv:
            self._stats["snaps"] += 1
            self._last_snap = (str(path), time.time(), len(body))
            self._snap_token += 1
            self._cv.notify_all()
        return path

    # ------------------------------------------------------------------
    # 端侧姿态判定：由 SerialBridge 收到 HBT 时喂进来
    # ------------------------------------------------------------------
    def set_ai_state(self, payload: dict) -> None:
        """记录端侧上报的实时判定状态。

        payload 就是 HBT 的 JSON：{"st":0/1/2, "seq":.., "trunk":.., "wh":.., ...}
        st 的含义由端侧定义：0=正常 1=疑似 2=摔倒。这里不做任何"再判断"，
        端侧说是啥就是啥——判定逻辑只有一份，放两边迟早对不上。
        """
        if not isinstance(payload, dict):
            return
        with self._cv:
            prev_st = int(self._ai.get("st", 0)) if self._ai else 0
            self._ai = dict(payload)
            self._ai_ts = time.time()
            # 记下"这一轮异常从什么时候开始"。事件钉帧要用它当窗口下界：
            # 家属正在看实时画面时，环形缓冲里全是正常帧，按 ±40 秒取会把
            # 几十秒"人好好站着"的画面一起钉进回放里，正是需求里说的
            # "正常不用记录保存"。有这条时间戳，钉帧就只取事件开始之后的帧。
            new_st = int(payload.get("st", 0))
            if new_st > 0 and prev_st <= 0:
                self._ai_onset_ts = self._ai_ts
                self._ai_onset_normal_at = 0.0
            elif new_st <= 0 and prev_st > 0:
                # BUG-059（2026-11-16 实测 ev1237）：以前这里直接把 onset 清 0。
                # 但人真摔在地上时 pose 会隔几帧丢人，端侧的 st 于是逐级降回 0，
                # onset 就跟着被清掉。之后这一跤的 uncertain 事件再钉帧，窗口
                # 失去下界，把环形缓冲里几十秒「人好好站着」的画面全钉进回放——
                # 实测一次钉了 164 帧，家属点开看到 130 帧正常画面，以为系统瞎报。
                # 现在只记下"从此刻起又正常了"，不立刻清；真清由 ONSET_HOLD_S
                # 在 capture_event 里按时间判，或者新会话 reset 时清。
                self._ai_onset_normal_at = self._ai_ts
            self._cv.notify_all()

    def _posture_locked(self, now: float) -> dict:
        """把 _ai 翻译成给人看的结论。**调用方必须已经持有 self._cv**。

        跟 _fps_locked 一个道理：status() 在锁里调它，它自己绝不能再 `with self._cv`。
        """
        if self._ai is None:
            return {"st": -1, "code": "unknown", "text": "未知", "age_s": None}

        age = now - self._ai_ts
        if age > self.ai_stale_after:
            # 端侧不再报状态（脚本停了 / 串口断了），旧结论不能继续挂在界面上
            return {"st": -1, "code": "unknown", "text": "未知",
                    "age_s": round(age, 1),
                    "last_st": self._ai.get("st")}

        st = int(self._ai.get("st", -1))
        code, text = {
            0: ("normal", "正常"),
            1: ("suspected", "疑似摔倒"),
            2: ("confirmed", "摔倒"),
        }.get(st, ("unknown", "未知"))

        return {
            "st": st,
            "code": code,
            "text": text,
            "age_s": round(age, 1),
            "score": self._ai.get("sc"),          # 模型 Fall 置信度
            "trunk": self._ai.get("trunk"),       # 躯干偏离角度
            "wh": self._ai.get("wh"),             # 人体框宽高比
            "ev": self._ai.get("ev"),             # 几何证据命中数
            "faces": self._ai.get("fc"),          # 当前检测到的人脸数
            "persons": self._ai.get("pc"),        # 当前检测到的人体数
            "seq": self._ai.get("seq"),
            # 端侧"看不清"的原因码（no_box / box_small / lying_no_history）。
            # 有值 = 端侧这一帧没给出结论，页面上的"正常"要打个问号。
            # 它不改 st：判定逻辑只有一份在端侧，这里只如实转述。
            "unc": self._ai.get("unc") or "",
            "unc_n": self._ai.get("uncc"),        # 本心跳窗口内看不清的帧数
        }

    # ------------------------------------------------------------------
    # 读帧：给网页与复核用
    # ------------------------------------------------------------------
    def latest(self, max_age: float | None = None):
        """最新一帧。

        max_age 为 None 时用默认的 stale_after；传 0 或负数则不做年龄限制
        （复核取存证图时偶尔需要这个，但要清楚自己在干什么）。
        """
        limit = self.stale_after if max_age is None else float(max_age)
        with self._cv:
            if self._latest is None:
                return None
            if limit > 0 and (time.time() - self._latest_ts) > limit:
                return None
            return self._latest

    def latest_with_meta(self):
        with self._cv:
            if self._latest is None:
                return None
            age = time.time() - self._latest_ts
            return {
                "jpeg": self._latest,
                "seq": self._latest_seq,
                "age_s": round(age, 2),
                "stale": age > self.stale_after,
                "bytes": len(self._latest),
            }

    def wait_new(self, after_ts: float, timeout: float = 5.0):
        """等一帧比 after_ts 更新的帧。MJPEG 流用它，避免忙等烧 CPU。

        返回 (ts, jpeg) 或 None（超时）。
        """
        deadline = time.time() + timeout
        with self._cv:
            while True:
                if self._latest is not None and self._latest_ts > after_ts:
                    return (self._latest_ts, self._latest)
                remain = deadline - time.time()
                if remain <= 0:
                    return None
                self._cv.wait(remain)

    # ------------------------------------------------------------------
    # 抓拍：要求板子拍一张高清的
    # ------------------------------------------------------------------
    def grab(self, timeout: float = 6.0) -> dict:
        """让板子抓一张高质量图。

        返回 {"ok": bool, ...}。
        ok=False 的三种情况要分清，别混成一句"失败了"：
          - 没串口（cmd_sender 没接上）→ 上层根本没接线
          - 发了但板子没回 → 板子忙/指令丢了/板子没在跑取流脚本
          - 并发抓拍 → 上一次还没回来
        """
        if self.cmd_sender is None:
            return {"ok": False, "error": "未接串口，无法下发抓拍指令"}

        with self._cv:
            if self._grab_busy:
                return {"ok": False, "error": "上一次抓拍还没结束"}
            self._grab_busy = True
            token = self._snap_token
            # 抓拍指令发出前先把"最新预览帧"记下来，万一板子没回抓拍帧，
            # 至少还能退回用预览帧，而不是让整条复核链断掉。
            fallback = self._latest

        t0 = time.time()
        try:
            self.cmd_sender(b"GRAB\n")
            deadline = t0 + timeout
            with self._cv:
                while self._snap_token == token:
                    remain = deadline - time.time()
                    if remain <= 0:
                        break
                    self._cv.wait(remain)

                if self._snap_token != token and self._last_snap:
                    path, ts, n = self._last_snap
                    return {"ok": True, "path": path, "bytes": n,
                            "latency_ms": int((time.time() - t0) * 1000),
                            "source": "board_snap"}

            # 板子没回抓拍帧，退回预览帧
            if fallback is not None:
                return {"ok": False, "error": "板子未回抓拍帧，已退回最新预览帧",
                        "fallback_jpeg_len": len(fallback),
                        "fallback_age_s": round(time.time() - self._latest_ts, 2),
                        "latency_ms": int((time.time() - t0) * 1000)}
            return {"ok": False, "error": "板子未回抓拍帧，且无可用预览帧",
                    "latency_ms": int((time.time() - t0) * 1000)}
        finally:
            with self._cv:
                self._grab_busy = False

    # ------------------------------------------------------------------
    # 事件钉帧：把"出事那几秒"留在磁盘上
    # ------------------------------------------------------------------
    def window(self, before_s: float = 2.0, after_s: float = 0.0,
               around: float | None = None) -> list:
        """取 around 前后各若干秒的帧，返回 [(ts, seq, bytes)]，按时间升序。

        around 为 None 表示"现在"。比较一律用**到达时刻**，不用端侧的 ts：
        端侧的 ticks_ms 是上电计时，跟主机墙钟压根不是一个坐标系。
        """
        t = time.time() if around is None else float(around)
        lo, hi = t - float(before_s), t + float(after_s)
        with self._cv:
            return [f for f in self._ring if lo <= f[0] <= hi]

    def capture_event(self, event_id: int, before_s: float | None = None,
                      after_s: float = 3.0, on_done=None, stage: str = "") -> bool:
        """后台把事件前后的帧钉到磁盘。**绝不阻塞串口线程**。

        串口线程每秒要吞五帧、四十几 KB。在这儿 sleep 两秒等"后段帧"，
        等于把 UART 读缓冲撑爆——帧会真的丢，连带把事件后面的画面一起弄没。
        所以开线程去等，串口该干嘛干嘛。

        2026-11-16 改：端侧改成"只在事件期间推帧"（正常状态不推），
        于是环形缓冲里天然只剩事件帧，"事件前 40 秒"其实等于"这次事件从头"。
        好处是完全对上需求——回放就是「疑似 → 跌倒」那一段，
        不会被几分钟'人好好坐着'的画面稀释掉，也不用在盘上留无用的正常帧。

        BUG-059（同日实测）：上面的前提只在"没人看实时画面"时成立。家属一开
        实时画面，端侧就进常推模式，环形缓冲里又全是正常帧；此时若 onset 恰好
        被清空（st 逐级降回 0 导致），40 秒窗就会把满满一屏"人好好站着"钉进回放。
        所以窗口改成按 stage 分档兜底，不再无条件信 40 秒。
        """
        if before_s is None:
            # uncertain 多给一点：它常是"跌倒前兆"，家属要看的上下文比 confirmed 长。
            # 但绝不能回到 40 秒——那是整个环形缓冲，等于把正常画面重新灌回来。
            before_s = {"confirmed": 3.0, "suspected": 3.0,
                        "uncertain": 6.0}.get(str(stage or "").lower(), 6.0)
        t0 = time.time()

        def run():
            try:
                if after_s > 0:
                    time.sleep(float(after_s))
                frames = self.window(before_s, after_s, around=t0)
                # 只保留"这一轮异常开始之后"的帧。家属正开着实时画面时，
                # 环形缓冲里前面全是正常画面；不过滤的话会把几十秒"人好好站着"
                # 一起钉进回放里——需求要的就是「疑似 → 跌倒」这一段，
                # 正常状态不该留下任何一帧。
                # 减 0.5 秒是给心跳延迟留的余量：端侧进入疑似到 HBT 到达主机会晚
                # 半拍，卡太死会把"刚要倒"的第一帧削掉。
                # BUG-059：onset 只在"这一轮异常"内有效。端侧已经报正常超过
                # ONSET_HOLD_S，说明上一段异常早结束了，再拿旧的 onset 当下界
                # 只会把窗口裁得莫名其妙（甚至一帧不剩）。这时候直接丢弃 onset。
                onset = self._ai_onset_ts
                if onset > 0:
                    normal_at = self._ai_onset_normal_at
                    if normal_at > 0 and t0 - normal_at > ONSET_HOLD_S:
                        onset = 0.0
                if onset > 0:
                    kept = [f for f in frames if f[0] >= onset - 0.5]
                    if kept:
                        frames = kept
                if not frames:
                    return
                self.thumbs_dir.mkdir(parents=True, exist_ok=True)
                names = []
                for i, (ts, seq, body) in enumerate(frames):
                    nm = "ev%d_%03d.jpg" % (event_id, i)
                    (self.thumbs_dir / nm).write_bytes(body)
                    names.append(nm)
                # 每帧相对事件时刻的秒数（负=事件之前）。多帧复核要把这个交给模型，
                # 让它知道"先看到什么、后看到什么"——用序号乘平均帧间隔去估是错的，
                # 3.5 fps 下抖动能有 ±0.15 s，跨 4 秒窗口就能把顺序搞混。
                rel_ts = [round(ts - t0, 3) for ts, _, _ in frames]
                # 缩略图取"离事件时刻最近"的那帧，不是前两秒的第一帧：
                # 家属点开告警要看的是摔倒当下，不是他还在走路的时候。
                best = min(range(len(frames)), key=lambda k: abs(frames[k][0] - t0))
                if on_done:
                    on_done(event_id, names, names[best], frames[best][2], rel_ts)
            except Exception as e:
                print("[EVFRM] 事件 %s 钉帧失败：%s" % (event_id, e))

        threading.Thread(target=run, daemon=True,
                         name="evfrm-%s" % event_id).start()
        return True

    # ------------------------------------------------------------------
    def _fps_locked(self) -> float:
        """算帧率。**调用方必须已经持有 self._cv**。

        单独拆出来是因为 status() 是在锁里调它的。如果直接调 fps()，
        而 fps() 又要 `with self._cv`，threading.Lock 不可重入，就会自己
        锁死自己——表现为服务在 Listen、TCP 能连上，但任何一个 HTTP 请求
        都永远等不到响应。这个坑踩过一次，记在这里。
        """
        if len(self._stamps) < 2:
            return 0.0
        span = self._stamps[-1] - self._stamps[0]
        if span <= 0:
            return 0.0
        return round((len(self._stamps) - 1) / span, 2)

    def fps(self) -> float:
        """最近 fps_window 帧的平均帧率。样本不足 2 个就是 0，别硬凑。"""
        with self._cv:
            return self._fps_locked()

    def status(self) -> dict:
        now = time.time()
        with self._cv:
            age = (now - self._latest_ts) if self._latest_ts else None
            s = dict(self._stats)
            return {
                "live": bool(self._latest is not None and age is not None
                             and age <= self.stale_after),
                "age_s": round(age, 2) if age is not None else None,
                "fps": self._fps_locked(),
                "latest_seq": self._latest_seq,
                "latest_bytes": len(self._latest) if self._latest else 0,
                "stale_after_s": self.stale_after,
                "avg_bytes": round(s["bytes"] / s["frames"], 1) if s["frames"] else 0,
                "frames": s["frames"],
                "bytes": s["bytes"],
                "snaps": s["snaps"],
                "bad": s["bad"],
                "seq_gaps": s["seq_gaps"],
                "last_snap": self._last_snap[0] if self._last_snap else None,
                "grab_busy": self._grab_busy,
                "uptime_s": round(now - self._connected_at, 1),
                # 推流状态单独给一份：live 只说明"最近有没有新帧"，按需推流下
                # 没人看的时候它天然是 false，不能拿它当成"板子挂了"。
                "stream_on": bool(self._live),
                "viewer_idle_s": round(now - self._last_view_ts, 1)
                                 if self._last_view_ts else None,
                "posture": self._posture_locked(now),
            }

    def reset(self) -> None:
        """串口重连时调用：旧会话的帧不能让新会话看着像"还活着"。"""
        with self._cv:
            self._latest = None
            self._latest_seq = 0
            self._latest_ts = 0.0
            self._stamps.clear()
            self._last_seq = 0
            self._connected_at = time.time()
            # 上一个会话的"摔倒"结论绝不能带进新会话——新板子还没说过话
            self._ai = None
            self._ai_ts = 0.0
            self._ai_onset_ts = 0.0
            self._ai_onset_normal_at = 0.0
            self._cv.notify_all()


# ----------------------------------------------------------------------
def multipart_stream(hub: CameraHub, boundary: str = "fallcareframe",
                     max_fps: float = 12.0, idle_timeout: float = 30.0):
    """生成 multipart/x-mixed-replace 的 MJPEG 流。

    为什么限 max_fps：UART 就给到那么多帧，浏览器那边要太快只是空转。
    为什么有限 idle_timeout：断流时不能把连接永远挂着，得让浏览器知道"没了"。
    """
    interval = 1.0 / max_fps if max_fps > 0 else 0.0
    last_ts = 0.0
    idle_since = time.time()

    while True:
        # 这条连接还活着就算"有人在看"。放在循环开头而不是外面，
        # 是因为 MJPEG 是长连接：只记一次的话，8 秒后守护线程就把推流关了，
        # 画面会莫名其妙冻住。
        hub.note_viewer()
        frame = hub.wait_new(last_ts, timeout=2.0)
        if frame is None:
            if time.time() - idle_since > idle_timeout:
                return
            continue

        ts, jpeg = frame
        if ts <= last_ts:
            continue
        last_ts = ts
        idle_since = time.time()

        yield (b"--" + boundary.encode() + b"\r\n"
               b"Content-Type: image/jpeg\r\n"
               b"Content-Length: " + str(len(jpeg)).encode() + b"\r\n\r\n"
               + jpeg + b"\r\n")

        if interval:
            time.sleep(interval)
