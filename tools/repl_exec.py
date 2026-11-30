#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MicroPython / CanMV raw REPL 客户端（Windows 版，比 mpremote 抗卡死）。

为什么不用 mpremote：mpremote 在板内脚本抛异常时不一定走 exit_raw_repl，
板子会卡在 raw REPL 等待 Ctrl-B，之后所有握手全部失败。本脚本任何时刻
都允许强制发 Ctrl-B 把板子救回普通 REPL。

用法：
    python repl_exec.py "print(123)"              # 执行一行代码
    python repl_exec.py --file /sdcard/trace.txt  # 读取板内文本文件
    python repl_exec.py --exec-file local.py      # 把本地 .py 送进板子执行

退出码：0 正常；1 串口打不开；2 板内抛异常。
"""

import os
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")

import serial  # noqa: E402

PORT = "COM3"
BAUD = 115200
# 板内脚本跑得久（比如上屏测帧率）就得放宽这个值，否则会被误判成卡死
EXEC_TIMEOUT = float(os.environ.get("REPL_TIMEOUT", "30"))


class BoardTimeout(TimeoutError):
    """板子没在预期时间内回结束标记。buf 里是超时前收到的全部字节 —— 卡死排查全靠它。"""

    def __init__(self, msg, buf):
        super().__init__(msg)
        self.buf = buf


class Repl:
    def __init__(self, port=PORT, baud=BAUD, ser=None):
        # ser 传进来时复用外部已经打开、并且已经确认过提示符的句柄。
        # 为什么需要这个：K230 的 USB CDC 一旦在"设备还没就绪"时被写入，
        # 主机侧写超时之后整条管道就死了（连 \r\n 都写不进去），
        # 只能物理复位。所以调用方要先只读等 >>>，再把句柄交进来，
        # 绝不允许这里自己去 open 然后盲写（board_put 就是这么踩的）。
        if ser is not None:
            self.ser = ser
        else:
            self.ser = serial.Serial(port, baud, timeout=0.05, write_timeout=5,
                                     dsrdtr=False, rtscts=False, xonxoff=False)

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass

    # ---------- 底层读写 ----------
    def _drain(self, seconds):
        buf = b""
        t0 = time.time()
        while time.time() - t0 < seconds:
            n = self.ser.in_waiting
            if n:
                buf += self.ser.read(n)
            else:
                time.sleep(0.01)
        return buf

    def _read_until(self, token, timeout):
        buf = b""
        t0 = time.time()
        while time.time() - t0 < timeout:
            n = self.ser.in_waiting
            if n:
                buf += self.ser.read(n)
                if buf.endswith(token):
                    return buf
            else:
                time.sleep(0.01)
        raise BoardTimeout("等待 %r 超时" % (token,), buf)

    # ---------- 进 / 出 raw REPL ----------
    def enter_raw(self):
        self.ser.write(b"\r\x03")          # Ctrl-C 打断当前程序
        self._drain(0.35)
        self.ser.write(b"\x01")            # Ctrl-A 进 raw
        self._read_until(b"raw REPL; CTRL-B to exit\r\n>", 3.0)
        self._drain(0.05)

    def exit_raw(self):
        """无条件退出 raw REPL —— 不依赖板子当前状态，任何时刻都能救回。

        板子卡死时串口写会阻塞到 write_timeout 抛异常，这里必须吞掉，
        否则 finally 里再抛一个异常会把原始的超时证据盖掉。
        """
        for payload, wait in ((b"\x02", 0.25), (b"\r\x03", 0.25), (b"\x02", 0.15)):
            try:
                self.ser.write(payload)
            except Exception:
                break
            self._drain(wait)

    def exec(self, src):
        """把源码送进板子执行，返回 (stdout, stderr)。

        结束标记用 b"\\x04>" 而不是 b"\\x04"：raw REPL 的收尾是
        ``OK \\x04 <stdout> \\x04 <stderr> \\x04>``，其中两个 \\x04 常常
        在同一批字节里到达，用单个 \\x04 做 endswith 判断会直接跨过去，
        然后一直等到超时（实测踩过）。
        """
        self.enter_raw()
        try:
            payload = src.encode("utf-8")
            for i in range(0, len(payload), 256):
                self.ser.write(payload[i:i + 256])
                self._drain(0.01)
            self.ser.write(b"\x04")        # Ctrl-D 执行
            raw = self._read_until(b"\x04>", EXEC_TIMEOUT)
        finally:
            self.exit_raw()

        body = raw[:-2]                     # 去掉尾部 \x04>
        # 实测板子回的形态是 b"OK<stdout>\x04<stderr>"，OK 与 stdout 之间
        # 没有任何分隔符（不是 OK\r\n 才接内容），所以只能按前缀切。
        if body.startswith(b"OK"):
            body = body[2:]
        i = body.find(b"\x04")
        if i >= 0:
            out, err = body[:i], body[i + 1:]
        else:
            out, err = body, b""
        return out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def main():
    args = sys.argv[1:]

    if not args:
        print(__doc__)
        return 0

    src = None
    if args[0] == "--file":
        path = args[1]
        src = ("f=open(%r)\nd=f.read()\nf.close()\n"
               "print(len(d))\nprint(d)\n" % path)
    elif args[0] == "--exec-file":
        with open(args[1], encoding="utf-8") as fh:
            src = fh.read() + "\n"
    elif args[0] == "--ls":
        src = "import os\nfor n in os.listdir(%r):\n    print(n)\n" % args[1]
    else:
        src = args[0] + "\n"

    try:
        r = Repl()
    except Exception as exc:
        print("[FATAL] 串口打开失败：%s" % exc)
        print("       多半是上一条命令被中断、句柄没释放 → 拔插 USB 重新枚举")
        return 1

    try:
        out, err = r.exec(src)
    except BoardTimeout as exc:
        # 板子卡死时这是**最有价值**的输出：超时之前收到的字节就是它死前说的最后几句话。
        # 只报「超时」等于把证据扔了。
        print("[TIMEOUT] %s，共收到 %d 字节" % (exc, len(exc.buf)))
        partial = exc.buf
        if partial.startswith(b"OK"):
            partial = partial[2:]
        text = partial.replace(b"\x04", b"").decode("utf-8", "replace")
        print("--- 卡死前收到的板端输出 ---")
        print(text.rstrip())
        return 2
    finally:
        r.close()

    if out:
        print(out, end="" if out.endswith("\n") else "\n")
    if err.strip():
        sys.stderr.write("[board stderr]\n" + err)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
