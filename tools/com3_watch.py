#!/usr/bin/env python3
"""COM3 守望：一直盯着 K230 的原生 USB CDC，等 REPL 开口。

用途：判断「板子到底有没有在 COM3 上说话」。开机日志、`>>>` 提示符、
脚本报错都会出现；只要收到任何一个字节，就说明通道是通的。

做法：
  - 打开端口并置位 DTR/RTS（MicroPython 的 USB VCP 需要 DTR 才会输出）
  - 每 2 秒敲一次 Ctrl-C（0x03），这是中断当前脚本、逼出 REPL 的标准动作
  - 收到数据立刻带时间戳打印，命中 >>> 就判定成功并退出

无副作用：不写板子存储，不执行任何会落盘的操作。
Ctrl-C 只会打断板子当前跑着的脚本（断电即恢复）。
"""

import sys
import time
import datetime

sys.stdout.reconfigure(encoding="utf-8")

import serial  # noqa: E402

PORT = sys.argv[1] if len(sys.argv) > 1 else "COM3"
SECONDS = int(sys.argv[2]) if len(sys.argv) > 2 else 150


def main():
    print("=" * 62)
    print("守望 %s，最长 %d 秒（每 2 秒发一次 Ctrl-C）" % (PORT, SECONDS))
    print("=" * 62, flush=True)

    try:
        ser = serial.Serial(PORT, 115200, timeout=0.05)
    except Exception as e:
        print("!! 打不开 %s: %s" % (PORT, e))
        print("   有别的程序（IDE / 串口助手）正占着它，先关掉。")
        return

    try:
        ser.dtr = True
        ser.rts = True
    except Exception:
        pass

    t0 = time.time()
    total = 0
    hit_repl = False
    next_poke = 0.0
    pending = b""

    try:
        while time.time() - t0 < SECONDS:
            # 定时敲 Ctrl-C
            if time.time() >= next_poke:
                try:
                    ser.write(b"\x03")
                    ser.flush()
                except Exception as e:
                    print("[%s] 写入失败: %s" % (_ts(), e), flush=True)
                    break
                next_poke = time.time() + 2.0

            n = ser.in_waiting
            if not n:
                time.sleep(0.05)
                continue

            chunk = ser.read(n)
            total += len(chunk)
            pending += chunk
            text = chunk.decode("utf-8", "replace")
            print("[%s] +%d 字节: %s" % (
                _ts(), len(chunk),
                text.replace("\r", "\\r").replace("\n", "\\n")[:250]), flush=True)

            if b">>>" in pending:
                hit_repl = True
                print("\n*** 命中 >>> —— REPL 活着，IDE 可以连 ***", flush=True)
                break
    finally:
        ser.close()

    print("=" * 62)
    if hit_repl:
        print("结论: REPL 正常（共收 %d 字节）" % total)
    elif total == 0:
        print("结论: 全程 0 字节 —— 这个口没有固件在应答")
        print("      可能：板子跑在综合例程/某个 AI 例程里，控制台被占；")
        print("            或者固件卡死，需要断电重启。")
    else:
        print("结论: 收到 %d 字节但没看到 >>> —— 通道通，REPL 状态需再看" % total)
    print("=" * 62)


def _ts():
    return datetime.datetime.now().strftime("%H:%M:%S")


if __name__ == "__main__":
    main()
