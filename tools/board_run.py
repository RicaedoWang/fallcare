#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""board_run.py —— 一次搞定「软复位 → 等板子起来 → 跑板内脚本 → 实时吐日志」。

为什么要先复位
--------------
实测过：同一个解释器会话里跑完一轮 ai_mix，即使 finally 里老老实实
sensor.stop() / uart.deinit() / Display.deinit() / MediaManager.deinit()，
下一轮预热完只剩 1424 KB 堆（干净启动是 3700 KB）。
内存没还回来，三模型 + 屏 一上就是第一帧卡死。

所以在跑的层面解决：每轮都从头来过。软复位比物理按键省事，而且干净。

为什么要实时吐日志
------------------
repl_exec.py 是「跑完一次性打印」，长任务中途完全看不见，只能干等。
这里边收边打，卡住时最后一行就是证据，不用等超时。

用法：
    python tools/board_run.py /sdcard/ai_mix.py --frames 2400
    python tools/board_run.py /sdcard/ai_mix.py --frames 0        # 不限帧
    python tools/board_run.py /sdcard/ai_mix.py --frames 200 --no-reset
"""

import argparse
import os
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import serial  # noqa: E402
import serial.tools.list_ports as list_ports  # noqa: E402

from repl_exec import Repl, BoardTimeout, PORT, BAUD  # noqa: E402

BOOT_WAIT = 16.0        # 软复位后等多久再尝试连（K230 起来大约 8~12 秒）


def port_present(dev=PORT):
    return any(p.device == dev for p in list_ports.comports())


def soft_reset():
    """发 machine.reset()。设备会当场消失，所以几乎所有异常都是正常的。"""
    print("[1/4] 软复位板子…")
    try:
        r = Repl()
    except Exception as exc:
        print("      串口打不开（%s），跳过复位直接跑" % exc)
        return False
    try:
        r.enter_raw()
        r.ser.write(b"import machine\nmachine.reset()\n\x04")
    except Exception:
        pass
    finally:
        try:
            r.ser.close()
        except Exception:
            pass
    return True


def wait_boot():
    print("[2/4] 等板子重新枚举 + 启动…")
    t0 = time.time()
    # 先等它从设备管理器里消失
    while time.time() - t0 < 8 and port_present():
        time.sleep(0.2)
    # 再等它回来
    while time.time() - t0 < BOOT_WAIT + 8:
        if port_present():
            break
        time.sleep(0.2)
    time.sleep(4.0)          # 枚举成功不等于 REPL 就绪，留点余量
    print("      用时 %.1fs，端口%s" % (time.time() - t0,
                                   "在" if port_present() else "仍缺失"))


def build_src(remote, frames):
    """把板内脚本 exec 进一个独立命名空间，再改 MAX_FRAMES。

    不能直接 exec 整文件：那样底部 __main__ 分支会立刻按默认值开跑，
    改 MAX_FRAMES 就来不及了。__name__ 设成别的名字就能只加载不启动。
    """
    return (
        "ns = {'__name__': 'ai_mix_mod'}\n"
        "exec(open(%r).read(), ns)\n"
        "ns['MAX_FRAMES'] = %d\n"
        "ns['_run']()\n" % (remote, frames)
    )


def run_stream(r, src, timeout, log_path):
    """边收边打印。协议字节（OK 前缀、\\x04 分隔符）随手丢掉。"""
    r.enter_raw()
    logf = open(log_path, "wb") if log_path else None
    head = True
    seen_crlf = False
    try:
        payload = src.encode("utf-8")
        for i in range(0, len(payload), 256):
            r.ser.write(payload[i:i + 256])
            r._drain(0.01)
        r.ser.write(b"\x04")

        buf = b""
        t0 = time.time()
        last = t0
        while True:
            if time.time() - t0 > timeout:
                print("\n[TIMEOUT] %.0fs 到点，最后收到的内容就是上面这些" % timeout)
                return 2
            n = r.ser.in_waiting
            if n:
                chunk = r.ser.read(n)
                buf += chunk
                last = time.time()
                if logf:
                    logf.write(chunk)
                txt = chunk.replace(b"\x04", b"").decode("utf-8", "replace")
                if head:
                    # 板子回的第一段以 "OK" 开头，没有换行分隔，只能切掉前缀
                    txt = txt[2:] if txt.startswith("OK") else txt
                    head = False
                if txt:
                    sys.stdout.write(txt)
                    sys.stdout.flush()
                seen_crlf = True
                if buf.endswith(b"\x04>"):
                    print("\n[3/4] 脚本正常结束")
                    return 0
            else:
                if seen_crlf and time.time() - last > 45:
                    print("\n[STALL] 45 秒没有任何输出，八成又卡进 C 层了")
                    return 3
                time.sleep(0.01)
    finally:
        if logf:
            logf.close()
        r.exit_raw()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("remote", help="板内脚本路径，如 /sdcard/ai_mix.py")
    ap.add_argument("--frames", type=int, default=0, help="MAX_FRAMES，0 = 不限")
    ap.add_argument("--timeout", type=float, default=1800,
                    help="整轮最长等多久（秒）")
    ap.add_argument("--no-reset", action="store_true", help="跳过软复位")
    ap.add_argument("--log", default="data/board_run.log", help="落地日志路径")
    args = ap.parse_args()

    if not args.no_reset:
        if soft_reset():
            wait_boot()
    else:
        print("[1/4] 跳过复位")
        time.sleep(1.0)

    print("[4/4] 开跑 %s  frames=%d" % (args.remote, args.frames))
    src = build_src(args.remote, args.frames)

    try:
        r = Repl()
    except Exception as exc:
        print("[FATAL] 串口打不开：%s" % exc)
        print("       板子可能还卡在上一次，需要物理 RESET")
        return 1
    try:
        return run_stream(r, src, args.timeout, args.log)
    except BoardTimeout as exc:
        print("[TIMEOUT] %s，收到 %d 字节" % (exc, len(exc.buf)))
        print(exc.buf.decode("utf-8", "replace")[-800:])
        return 2
    finally:
        r.close()


if __name__ == "__main__":
    sys.exit(main())
