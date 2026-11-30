#!/usr/bin/env python3
"""扫描所有串口，找出哪一个上面有 MicroPython REPL 在应答。

为什么要它
----------
CanMV IDE 连不上、COM3 对 Ctrl-C 零响应，说明「哪个口是控制台」这件事
光靠猜没用。这个工具不看设备名、不看驱动、不依赖 IDE，只做一件事：
往每个口发 Ctrl-C，看谁回话。谁回话，控制台就在谁身上。

用法
----
    python tools/repl_scan.py                 # 扫全部串口
    python tools/repl_scan.py COM4 COM5       # 只扫指定的

判读
----
    REPL   -> 收到 >>> 或 "MicroPython" 字样，这就是控制台
    BYTES  -> 有字节但不是 REPL（可能是启动日志、或波特率不对的乱码）
    SILENT -> 一个字节都没有

只读不写：除了 Ctrl-C(0x03) 和 Ctrl-B 之外不发任何东西，不改板子存储。
Ctrl-C 只会打断板上正在跑的脚本，断电即恢复。
"""

import sys
import time

sys.stdout.reconfigure(encoding="utf-8")

import serial  # noqa: E402
from serial.tools import list_ports  # noqa: E402

BAUDS = [115200, 921600, 1500000]
READ_WIN = 0.9          # 每次刺激后读多久


def stim(ser):
    """往端口里戳几下，逼 REPL 说话。"""
    for ch in (b"\x03", b"\x03", b"\r\n", b"\x02"):
        ser.write(ch)
        ser.flush()
        time.sleep(0.08)


def sample(port, baud):
    """打开端口、戳一下、收集所有回来的字节。"""
    try:
        ser = serial.Serial(port, baud, timeout=0.1)
    except Exception as e:
        return None, "打不开: %s" % str(e)[:70]

    buf = b""
    try:
        try:
            ser.dtr = True
            ser.rts = True
        except Exception:
            pass
        # 先清掉残留
        try:
            ser.reset_input_buffer()
        except Exception:
            pass

        stim(ser)

        t0 = time.time()
        while time.time() - t0 < READ_WIN:
            try:
                n = ser.in_waiting
            except Exception as e:
                return buf, "读时句柄失效: %s" % str(e)[:60]
            if n:
                buf += ser.read(n)
                t0 = time.time()      # 有数据就继续等，别截断
            else:
                time.sleep(0.03)
    finally:
        try:
            ser.close()
        except Exception:
            pass
    return buf, ""


def classify(buf):
    if not buf:
        return "SILENT"
    txt = buf.decode("utf-8", "replace")
    if ">>>" in txt or "MicroPython" in txt or "Traceback" in txt:
        return "REPL"
    # 打印不出来的字节多 -> 大概率波特率不对
    printable = sum(1 for b in buf if 32 <= b < 127 or b in (9, 10, 13))
    if printable / max(1, len(buf)) < 0.75:
        return "BYTES/乱码"
    return "BYTES"


def main():
    want = sys.argv[1:]
    if want:
        ports = want
    else:
        ports = [p.device for p in list_ports.comports()]

    if not ports:
        print("没有任何串口。板子未插，或驱动未装。")
        return 0

    print("扫描 %d 个端口，波特率 %s" % (len(ports), BAUDS))
    print("=" * 68)

    results = []
    for port in ports:
        # 描述信息，便于对上物理口
        desc = ""
        for p in list_ports.comports():
            if p.device == port:
                desc = "%s | VID=%s PID=%s" % (p.description, p.vid, p.pid)
                break
        print("\n--- %s  [%s]" % (port, desc))

        best = None
        for baud in BAUDS:
            buf, err = sample(port, baud)
            if buf is None:
                print("  %-8d %s" % (baud, err))
                break
            kind = classify(buf)
            print("  %-8d %-10s %d 字节" % (baud, kind, len(buf)))
            if buf:
                preview = buf.decode("utf-8", "replace")
                preview = preview.replace("\r", "\\r").replace("\n", "\\n")
                print("            %s" % preview[:160])
            if kind == "REPL":
                best = (baud, kind, len(buf))
                break
            if buf and best is None:
                best = (baud, kind, len(buf))

        results.append((port, best))

    print("\n" + "=" * 68)
    print("汇总")
    for port, best in results:
        if best is None:
            print("  %-6s 静默" % port)
        else:
            print("  %-6s baud=%-8d %s (%d 字节)" % (port, best[0], best[1], best[2]))

    hit = [p for p, b in results if b and b[1] == "REPL"]
    if hit:
        print("\n结论: 控制台在 %s" % ", ".join(hit))
        print("下一步: mpremote connect %s exec \"print('ok')\"" % hit[0])
    else:
        noisy = [p for p, b in results if b]
        if noisy:
            print("\n结论: 有口在说话但不像 REPL（%s），可能波特率不对或只是启动日志"
                  % ", ".join(noisy))
        else:
            print("\n结论: 全部静默。控制台不在这些口上，或板子未运行。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
