#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
serial_bridge.py —— 串口收包线程 + 帧处理器

职责
----
把 tools/serial_log.py 那个已经验证过的解析器接上数据库：解析出的每一条帧，
按类型分别落库（事件）、落盘（缩略图）、计数（心跳/坏帧）。

刻意做成两层
------------
Receiver  只管"帧 → 数据库"，不认识串口。所以回放工具可以不碰串口，
          直接把帧喂给同一个 Receiver，走的是和真机完全相同的入库路径。
SerialBridge 只管"串口 → 字节 → 解析器 → Receiver"。拔线、插回、重连都在这一层。

这样做的收益：回放测出来的行为，就是真机开机后的行为，不存在"两套逻辑各测一遍"。

用法
----
    from server import db, config
    from server.serial_bridge import SerialBridge
    cfg = config.load(); cfg.ensure_dirs()
    conn = db.open_db(cfg.db_path)
    bridge = SerialBridge(cfg, conn)
    bridge.start()          # 后台线程
    ...
    bridge.stop()
"""

from __future__ import annotations

import importlib.util
import threading
import time
from pathlib import Path

from . import db

# 图帧与事件帧共用同一条串口，但归宿完全不同：
#   EVT/THB/HBT -> Receiver -> 数据库（事件语义）
#   FRM（预览）/SNP（抓拍） -> CameraHub（只留最新一帧，不落 events 表）
# 分流就在这一层做。预览帧每秒十来张，塞进 events 表纯粹是灌垃圾。

ROOT = Path(__file__).resolve().parent.parent


def _load_frame_parser():
    """按文件路径加载 tools/serial_log.py 里的 FrameParser。

    目录名带连字符，无法作为包 import，只能这样加载。好处是解析逻辑只有一份，
    PC 收包工具和服务端不会各写一遍然后慢慢走偏。
    """
    path = ROOT / "tools" / "serial_log.py"
    spec = importlib.util.spec_from_file_location("fallcare_serial_log", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.FrameParser


FrameParser = _load_frame_parser()


class Receiver:
    """帧处理器：不碰串口，只负责把帧写进库。"""

    def __init__(self, conn, session_id: int, thumbs_dir: Path,
                 source: str = "live", verbose: bool = False):
        self.conn = conn
        self.session_id = session_id
        self.thumbs_dir = Path(thumbs_dir)
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        self.source = source
        self.verbose = verbose

        self.counts = {"EVT": 0, "THB": 0, "HBT": 0, "ACK": 0, "BAD": 0}
        self.dups = 0
        self.bad_seen = 0            # 坏帧累计（打印节流用，不打印不等于不管）
        self.last_event_id = {}      # seq -> event_id，供紧随其后的 THB 使用
        self.last_hbt = None
        self.on_event = None         # 回调，给 WebSocket 推送用
        self.on_hbt = None           # 回调，给 CameraHub 更新实时姿态状态用

    # ------------------------------------------------------------------
    def on_frame(self, kind: str, payload) -> None:
        self.counts[kind] = self.counts.get(kind, 0) + 1

        if kind == "EVT":
            self._on_event(payload)
        elif kind == "THB":
            self._on_thumb(payload)
        elif kind == "HBT":
            self.last_hbt = payload
            # 心跳里带着端侧的实时判定状态（st）。必须转发出去，否则"现在到底
            # 摔没摔"只能靠 events 表猜——而 events 表只在跃迁时留痕，恢复是空白的。
            if self.on_hbt is not None:
                try:
                    self.on_hbt(payload)
                except Exception:
                    pass
            if self.verbose:
                print("[HBT] %s" % payload)
        elif kind in ("ACK", "ACKLIVE"):
            # ACK 是帧确认，主机侧很少发，收到就是在对面调试。
            # ACKLIVE 是端侧对 LIVE1/LIVE0 的推流开关应答（payload 形如 "LIVE 1"）。
            # 两者都不需要落库，但都不能落进下面的坏帧分支——ACKLIVE 一旦被当坏帧，
            # bad_count 就会虚高，看板看着像在丢包，排查链路问题时会看错证据。
            pass
        else:
            # 坏帧必须计数，但不能条条打印：串口错位时一行二进制碎片里能切出
            # 三四十个"行"，7 fps 就是每秒两百多次 IO——既把日志撑爆，又把
            # HTTP 线程饿死，最后反过来拖慢串口读取，板子那边的 fps 都跟着掉。
            self.bad_seen += 1
            db.bump(self.conn, self.session_id, "bad_count")
            if self.verbose and (self.bad_seen <= 5 or self.bad_seen % 500 == 0):
                print("[BAD] 第 %d 条：%s" % (self.bad_seen, str(payload)[:80]))

    # ------------------------------------------------------------------
    def _on_event(self, evt: dict) -> None:
        inserted, event_id = db.insert_event(
            self.conn, self.session_id, evt, thumb_path=None, source=self.source
        )
        seq = evt.get("seq")
        if not inserted:
            self.dups += 1
            db.bump(self.conn, self.session_id, "dup_count")
            # 重传时 event_id 仍要记住，后面可能还跟着一条 THB
            if event_id:
                self.last_event_id[seq] = event_id
            if self.verbose:
                print("[EVT] seq=%s 重复，已忽略" % seq)
            return

        db.bump(self.conn, self.session_id, "evt_count")
        self.last_event_id[seq] = event_id
        if self.verbose:
            print("[EVT] seq=%s type=%s stage=%s score=%s"
                  % (seq, evt.get("type"), evt.get("stage"), evt.get("score")))
        if self.on_event:
            try:
                self.on_event(dict(evt, event_id=event_id))
            except Exception:
                pass

    def _on_thumb(self, payload) -> None:
        seq, body = payload
        event_id = self.last_event_id.get(seq)
        name = "%d_%d.jpg" % (self.session_id, seq)
        path = self.thumbs_dir / name
        path.write_bytes(body)

        if event_id is None:
            # 缩略图先于事件到达，说明帧序被打乱了。不丢，但如实记账。
            db.bump(self.conn, self.session_id, "bad_count")
            if self.verbose:
                print("[THB] seq=%s 找不到对应事件，已存图 %s" % (seq, name))
            return

        db.attach_thumb(self.conn, event_id, name, len(body))
        db.bump(self.conn, self.session_id, "thumb_count")
        if self.verbose:
            print("[THB] seq=%s %d B -> %s" % (seq, len(body), name))

    def summary(self) -> str:
        return ("EVT=%d THB=%d HBT=%d BAD=%d 重复=%d"
                % (self.counts["EVT"], self.counts["THB"],
                   self.counts["HBT"], self.counts["BAD"], self.dups))


class SerialBridge:
    """后台收包线程。拔线自动重连，不需要人工重启服务。"""

    def __init__(self, cfg, conn, verbose: bool = True, source: str = "live",
                 camera_hub=None):
        self.cfg = cfg
        self.conn = conn
        self.verbose = verbose
        self.source = source
        self.camera_hub = camera_hub    # 可为 None：不需要预览时不建这个对象

        self._stop = threading.Event()
        self._thread = None
        self.session_id = None
        self.receiver = None
        self.parser = FrameParser()

        self._ser = None
        self._write_lock = threading.Lock()
        self.frame_counts = {"FRM": 0, "SNP": 0}   # 图帧单列，不进 Receiver 的账

        self.state = "idle"          # idle / connecting / connected / error
        self.last_error = ""
        self.bytes_rx = 0
        # 外部挂的事件钩子（WebSocket 广播用）。注意 Receiver 每次重连都会新建，
        # 所以钩子挂在这一层，由 _run 在新建 Receiver 时转挂下去——不能只挂一次。
        self.on_event = None

    # ------------------------------------------------------------------
    def _pick_port(self) -> str:
        if self.cfg.serial_port:
            return self.cfg.serial_port
        from serial.tools import list_ports
        ports = [p.device for p in list_ports.comports()]
        if not ports:
            raise RuntimeError("没有可用串口")
        # 优先挑不是 K230 原生 CDC 的那个（CH342 出来的名字里带 CH34x / USB-Enhanced）
        for p in list_ports.comports():
            desc = (p.description or "") + (p.hwid or "")
            if "1A86" in desc.upper() or "CH34" in desc.upper() or "ENHANCED" in desc.upper():
                return p.device
        return ports[0]

    # ------------------------------------------------------------------
    def _run(self) -> None:
        import serial

        while not self._stop.is_set():
            port = None
            try:
                port = self._pick_port()
                self.state = "connecting"
                ser = serial.Serial(port, self.cfg.serial_baud, timeout=0.2)
                self._ser = ser

                self.session_id = db.start_session(self.conn, port, self.cfg.serial_baud, self.source)
                self.receiver = Receiver(self.conn, self.session_id,
                                         self.cfg.thumbs_dir, source=self.source,
                                         verbose=self.verbose)
                if self.on_event:
                    self.receiver.on_event = self.on_event
                # 心跳里的姿态状态也要转给摄像头汇聚点，网页/小程序才看得到「现在正常还是摔倒」
                if self.camera_hub is not None:
                    self.receiver.on_hbt = self.camera_hub.set_ai_state

                # 摄像头：换了一条串口就是换了一个新会话，旧帧不能留着冒充"还活着"。
                # 同时把写通道交给 CameraHub，抓拍指令才能发得出去。
                if self.camera_hub is not None:
                    self.camera_hub.reset()
                    self.camera_hub.cmd_sender = self.write

                self.state = "connected"
                if self.verbose:
                    print("[串口] 已连接 %s @ %d，会话 #%d"
                          % (port, self.cfg.serial_baud, self.session_id))

                while not self._stop.is_set():
                    # 有多少拿多少，绝不等凑满一整块。
                    #
                    # 这里踩过一个很隐蔽的坑：原来写的是 ser.read(4096)，它会一直
                    # 等到收满 4096 字节或超时。摄像头帧一来就是每秒六十多 KB，
                    # 等凑满的这段时间数据全堆在 CH342 的驱动缓冲里，缓冲一满就
                    # 悄悄丢字节。而定长帧读取靠的是"长度"这个承诺，少几个字节
                    # 就等于把一个 JPEG 的尾巴吃到下一帧头上——从此整条流错位，
                    # 表现为满屏 [BAD]，而且怎么等都等不回来。
                    # 用 in_waiting 即时取，不积压，就不丢。
                    waiting = ser.in_waiting
                    chunk = ser.read(waiting if waiting else 1)
                    if not chunk:
                        continue
                    self.bytes_rx += len(chunk)
                    for kind, payload in self.parser.feed(chunk):
                        # 图帧不进口库通道，直接进 CameraHub
                        if kind in ("FRM", "SNP"):
                            self.frame_counts[kind] = self.frame_counts.get(kind, 0) + 1
                            if self.camera_hub is not None:
                                seq, body = payload
                                if kind == "FRM":
                                    self.camera_hub.feed_frame(seq, body)
                                else:
                                    self.camera_hub.feed_snap(seq, body)
                            continue
                        self.receiver.on_frame(kind, payload)

            except Exception as e:
                self.state = "error"
                self.last_error = "%s: %s" % (type(e).__name__, e)
                if self.verbose:
                    print("[串口] %s，2 秒后重试" % self.last_error)
                self._stop.wait(2.0)
            finally:
                self._ser = None
                try:
                    ser.close()
                except Exception:
                    pass
                if self.session_id is not None:
                    db.end_session(self.conn, self.session_id)
                    if self.verbose and self.receiver:
                        print("[串口] 会话结束：%s" % self.receiver.summary())
                    self.session_id = None
                    self.receiver = None

    # ------------------------------------------------------------------
    def write(self, data: bytes) -> None:
        """向板子写字节。抓拍指令走这里。

        pyserial 的 write 不是线程安全的，而抓拍可能从任意一个 HTTP 线程发起，
        所以必须加锁。写失败直接抛——上层要能区分"指令没发出去"和"板子没回"。
        """
        ser = self._ser
        if ser is None:
            raise RuntimeError("串口未连接，写不出去")
        with self._write_lock:
            ser.write(data)

    def start(self) -> "SerialBridge":
        self._thread = threading.Thread(target=self._run, name="serial-bridge", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)

    def status(self) -> dict:
        return {
            "state": self.state,
            "port": self.cfg.serial_port or "(自动)",
            "baud": self.cfg.serial_baud,
            "session_id": self.session_id,
            "bytes_rx": self.bytes_rx,
            "last_error": self.last_error,
            "counts": self.receiver.counts if self.receiver else None,
            "frame_counts": dict(self.frame_counts),
            "camera": self.camera_hub.status() if self.camera_hub else None,
        }
