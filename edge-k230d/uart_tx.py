#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
uart_tx.py —— 端侧事件上行发送器（K230D / 任意 MicroPython 板）

职责
----
把结构化的看护事件打包成《端云协同家庭系统-技术方案》第四节约定的四类帧，
通过 UART 发出去，并负责「没收到 ACK 就重传，重传三次还不行就落盘补传」。

帧格式（与 PC 端 tools/serial_log.py 的解析器严格对齐）
----
  EVT <json>\\n                 事件帧
  THB <seq> <len>\\n<len 字节>   缩略图帧，必须紧跟在对应的 EVT 后面
  ACK <seq>\\n                  确认帧，方向是 PC/ESP32 -> 本板，本模块负责接收
  HBT <json>\\n                 心跳帧，不需要 ACK

为什么重传是整个帧重发
----
串口没有包边界，也不保证顺序之外的一致性。重发 EVT+THB 整块最简单：
PC 端按 seq 去重，重复的 EVT 只记一次，重复的 THB 只是同一个文件名再写一遍。
比「只重发头、再算偏移」那套脆弱方案可靠得多。

在板子上怎么用
----
    from machine import UART, FPIOA
    from uart_tx import UartTx

    fpioa = FPIOA()
    fpioa.set_function(40, FPIOA.UART1_TXD)     # 引脚号按底板原理图改
    fpioa.set_function(41, FPIOA.UART1_RXD)
    uart = UART(UART.UART1, 921600, 8, 0, 0)

    tx = UartTx(uart, dev="k230d-01")

    while True:
        # ... 你的视觉流水线，产出事件 ...
        tx.send_event({"type": "fall", "stage": "confirmed",
                       "score": 0.86, "ev": {...}}, thumb=jpeg_bytes)

        tx.tick()                                # 主循环里必须反复调用
        data = uart.read()
        if data:
            tx.feed_rx(data)                     # 收 ACK

注意
----
1. tick() 不调用就不会重传，这是最容易踩的坑。
2. seq 从 1 开始按进程递增，重启后归零。PC 端每次收包都会新建日志，
   所以重启不会误判为重复；但如果要跨重启接续，得把 seq 存到文件里。
3. 落盘的 spool 文件本身就是一段合法的帧流，补传时直接当字节流回放给
   serial_log.py 即可，不需要另写格式。
"""

import time

try:
    import ujson as json          # MicroPython
except ImportError:
    import json                   # CPython，跑单元测试时走这条


def _default_now_ms():
    """单调毫秒。MicroPython 用 ticks_ms，CPython 用 time.time()。"""
    f = getattr(time, "ticks_ms", None)
    if f is not None:
        return f()
    return int(time.time() * 1000)


def _now_ts():
    """墙上时钟毫秒，写进事件的 ts 字段。板子没校时的话这个值不可信。"""
    f = getattr(time, "time", None)
    if f is None:
        return 0
    v = f()
    # MicroPython 未校时的 RTC 返回的是开机秒数（很小），乘以 1000 也不像时间戳
    return int(v * 1000) if v > 1000000000 else int(v * 1000)


def _dumps(obj):
    return json.dumps(obj).encode("utf-8")


class UartTx(object):
    """事件上行发送器。接收任何带 write() 方法的对象，方便在 PC 上用假串口测。"""

    def __init__(self, uart, dev="k230d-01", now_ms=None,
                 ack_timeout_ms=800, max_retry=3,
                 spool_path="/sdcard/events.spool", on_log=None):
        self.uart = uart
        self.dev = dev
        self.now_ms = now_ms or _default_now_ms
        self.ack_timeout_ms = ack_timeout_ms
        self.max_retry = max_retry
        self.spool_path = spool_path
        self.on_log = on_log

        self._seq = 0
        self._pending = {}        # seq -> {"frame": bytes, "deadline": int, "retries": int}
        self._rx = b""

        self.stats = {
            "sent": 0, "resent": 0, "acked": 0,
            "timeout": 0, "spooled": 0, "heartbeat": 0,
        }

    # ---------------- 内部 ----------------
    def _next_seq(self):
        self._seq += 1
        return self._seq

    def _write(self, data):
        try:
            self.uart.write(data)
        except Exception as e:
            self._log("串口写失败: %s" % e)

    def _log(self, msg):
        if self.on_log is not None:
            try:
                self.on_log(msg)
            except Exception:
                pass

    def _spool(self, seq, frame):
        """重传失败后落盘。文件里存的就是原始帧流，可直接回放。"""
        if not self.spool_path:
            return
        try:
            f = open(self.spool_path, "ab")
            try:
                f.write(frame)
            finally:
                f.close()
            self.stats["spooled"] += 1
            self._log("seq=%d 落盘补传 -> %s" % (seq, self.spool_path))
        except Exception as e:
            self._log("落盘失败 seq=%d: %s" % (seq, e))

    # ---------------- 发 ----------------
    def send_event(self, payload, thumb=None, seq=None):
        """发一条事件。thumb 传 JPEG 字节则自动追加 THB 帧。

        返回本条事件的 seq，调用方可用它做后续关联（比如缩略图文件名）。
        """
        if seq is None:
            seq = self._next_seq()

        evt = dict(payload)
        evt["v"] = 1
        evt["seq"] = seq
        if "dev" not in evt:
            evt["dev"] = self.dev
        if "ts" not in evt:
            evt["ts"] = _now_ts()
        if thumb is not None:
            evt["thumb"] = len(thumb)

        frame = b"EVT " + _dumps(evt) + b"\n"
        if thumb is not None:
            frame += (b"THB " + str(seq).encode() + b" "
                      + str(len(thumb)).encode() + b"\n" + thumb)

        self._write(frame)
        self._pending[seq] = {
            "frame": frame,
            "deadline": self.now_ms() + self.ack_timeout_ms,
            "retries": 0,
        }
        self.stats["sent"] += 1
        return seq

    def send_heartbeat(self, fps=None, mem_free=None, extra=None):
        """发心跳。不登记 pending，丢了就丢了。"""
        hbt = {"dev": self.dev, "ts": _now_ts()}
        if fps is not None:
            hbt["fps"] = round(fps, 1) if isinstance(fps, float) else fps
        if mem_free is not None:
            hbt["mem_free"] = mem_free
        if extra:
            hbt.update(extra)
        self._write(b"HBT " + _dumps(hbt) + b"\n")
        self.stats["heartbeat"] += 1

    # ---------------- 收 ----------------
    def feed_rx(self, data):
        """喂入串口收到的字节，解析 ACK。"""
        self._rx += data
        while True:
            idx = self._rx.find(b"\n")
            if idx < 0:
                if len(self._rx) > 4096:      # 防垃圾数据撑爆内存
                    self._rx = b""
                return
            line = self._rx[:idx].strip()
            self._rx = self._rx[idx + 1:]
            if not line:
                continue
            if line.startswith(b"ACK "):
                try:
                    seq = int(line[4:])
                except ValueError:
                    continue
                if seq in self._pending:
                    del self._pending[seq]
                    self.stats["acked"] += 1
            elif line.startswith(b"NACK "):
                # 预留给「收到了但存不下」这种场景，目前不用
                pass

    # ---------------- 驱动 ----------------
    def tick(self):
        """主循环必须反复调用：处理超时重传，超限则落盘。"""
        now = self.now_ms()
        for seq in list(self._pending.keys()):
            item = self._pending[seq]
            if now < item["deadline"]:
                continue
            if item["retries"] < self.max_retry:
                item["retries"] += 1
                self._write(item["frame"])
                item["deadline"] = now + self.ack_timeout_ms
                self.stats["resent"] += 1
                self._log("重传 seq=%d 第 %d 次" % (seq, item["retries"]))
            else:
                del self._pending[seq]
                self.stats["timeout"] += 1
                self._spool(seq, item["frame"])

    # ---------------- 观测 ----------------
    def pending_count(self):
        return len(self._pending)

    def summary(self):
        s = self.stats
        return ("sent=%d resent=%d acked=%d timeout=%d spooled=%d hbt=%d pending=%d"
                % (s["sent"], s["resent"], s["acked"], s["timeout"],
                   s["spooled"], s["heartbeat"], len(self._pending)))
