#!/usr/bin/env python3
"""多口守望：盯着 K230 的所有串口，跨断电重启也不掉。

为什么需要它
------------
单开一次端口是抓不到开机日志的：你一拔线，Windows 就把设备节点删了，
旧句柄立刻报 `ClearCommError failed`，程序直接崩。而这个崩溃本身
恰恰说明「板子重新枚举了」——想看到开机那几秒的输出，只能
**断了自动重连**。

它做什么
--------
1. 同时守多个端口（默认 COM3/COM4/COM5）
2. 端口消失/句柄失效 → 记一笔，退避 0.5 秒后重开，不停
3. 每 2 秒往活着的口发一次 Ctrl-C（0x03），逼 REPL 出来说话
4. 收到任何字节立刻带时间戳落盘 + 打到屏幕
5. 命中 >>> 就标红提示

无副作用：不写板子存储。Ctrl-C 只会打断板上正在跑的脚本。
"""

import sys
import time
import os
import datetime

sys.stdout.reconfigure(encoding="utf-8")

import serial  # noqa: E402

PORTS = sys.argv[1].split(",") if len(sys.argv) > 1 else ["COM3", "COM4", "COM5"]
SECONDS = int(sys.argv[2]) if len(sys.argv) > 2 else 240
LOG = sys.argv[3] if len(sys.argv) > 3 else "data/port_watch.log"

# 先在「等端口出现」上耗多久，这段时间不计入 SECONDS。
# 默认 30 分钟：板子没插时先把耳朵竖着，插上那一刻自动进入守望阶段，
# 不用两边掐时间。
WAIT_SEC = 1800
for _i, _a in enumerate(sys.argv):
    if _a == "--wait-sec" and _i + 1 < len(sys.argv):
        WAIT_SEC = int(sys.argv[_i + 1])


def ts():
    return datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]


class Chan:
    """一个端口的自愈通道。"""

    def __init__(self, name, baud=115200):
        self.name = name
        self.baud = baud
        self.ser = None
        self.bytes = 0
        self.state = "closed"       # closed / open / retrying
        self.next_try = 0.0
        self.next_poke = 0.0
        self.pending = b""
        self.opened = 0

    def tick(self, now):
        if self.ser is None:
            if now < self.next_try:
                return
            try:
                s = serial.Serial(self.name, self.baud, timeout=0.05)
                try:
                    s.dtr = True
                    s.rts = True
                except Exception:
                    pass
                self.ser = s
                self.state = "open"
                self.opened += 1
                self.next_poke = now
                self.pending = b""
                emit("%-5s 打开成功（第 %d 次）" % (self.name, self.opened))
            except Exception as e:
                self.state = "retrying"
                self.next_try = now + 1.0
            return

        # 定时戳 Ctrl-C
        if now >= self.next_poke:
            try:
                self.ser.write(b"\x03")
                self.ser.flush()
                self.next_poke = now + 2.0
            except Exception as e:
                self.fail("写失败: %s" % e)
                return

        try:
            n = self.ser.in_waiting
        except Exception as e:
            self.fail("句柄失效: %s" % str(e)[:80])
            return

        if not n:
            return

        try:
            chunk = self.ser.read(n)
        except Exception as e:
            self.fail("读失败: %s" % str(e)[:80])
            return
        if not chunk:
            return
        self.bytes += len(chunk)
        self.pending += chunk
        text = chunk.decode("utf-8", "replace")
        emit("%-5s +%d 字节 | %s" % (
            self.name, len(chunk),
            text.replace("\r", "\\r").replace("\n", "\\n")[:220]))
        if b">>>" in self.pending:
            emit("")
            emit("*** %s 命中 >>> —— REPL 活着 ***" % self.name)
            emit("")

    def fail(self, why):
        emit("%-5s 掉线（%s），0.5 秒后重连" % (self.name, why))
        try:
            self.ser.close()
        except Exception:
            pass
        self.ser = None
        self.state = "retrying"
        self.next_try = time.time() + 0.5

    def close(self):
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None


_LOG_FH = None


def emit(msg):
    line = "[%s] %s" % (ts(), msg)
    print(line, flush=True)
    if _LOG_FH:
        _LOG_FH.write(line + "\n")
        _LOG_FH.flush()


def main():
    global _LOG_FH
    d = os.path.dirname(LOG)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    _LOG_FH = open(LOG, "a", encoding="utf-8")

    emit("=" * 64)
    emit("守望端口 %s，最长 %d 秒，日志 %s" % ("/".join(PORTS), SECONDS, LOG))
    emit("先等端口出现（最多 %d 分钟），出现后自动开始记录。" % (WAIT_SEC // 60))
    emit("现在可以拔插数据线了。断电重连会被记录，开机日志不会漏。")
    emit("=" * 64)

    chans = [Chan(p) for p in PORTS]

    # ---------- 阶段一：等端口出现 ----------
    # 板子没插的时候守着也没意义（端口连节点都不存在），
    # 所以先空等，一旦有任何一个口能打开就转入守望。
    tw = time.time()
    next_beat = tw + 60
    while time.time() - tw < WAIT_SEC:
        now = time.time()
        for c in chans:
            c.tick(now)
        if any(c.opened for c in chans):
            break
        if now >= next_beat:
            emit("…仍在等端口出现（已等 %d 秒）" % int(now - tw))
            next_beat = now + 60
        time.sleep(0.05)
    if not any(c.opened for c in chans):
        emit("等满 %d 秒仍无任何端口可打开，退出。板子可能一直没插。" % WAIT_SEC)
        for c in chans:
            c.close()
        _LOG_FH.close()
        return

    # ---------- 阶段二：真正守望 ----------
    emit("进入守望阶段（本段最长 %d 秒）" % SECONDS)
    t0 = time.time()
    try:
        while time.time() - t0 < SECONDS:
            now = time.time()
            for c in chans:
                c.tick(now)
            time.sleep(0.03)
    finally:
        for c in chans:
            c.close()
        emit("-" * 64)
        for c in chans:
            emit("%-5s 累计 %d 字节，打开 %d 次" % (c.name, c.bytes, c.opened))
        ok = [c for c in chans if c.bytes > 0]
        emit("有输出的端口: %s" % (", ".join(c.name for c in ok) if ok else "无（全部静默）"))
        emit("=" * 64)
        _LOG_FH.close()


if __name__ == "__main__":
    main()
