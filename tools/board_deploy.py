#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""board_deploy.py —— 一次串口连接里完成「写入 + 起跑」，专治 USB CDC 一写就死。

为什么需要这个脚本
------------------
2026-11-16 实测：K230 的 USB CDC（VID_1209 PID_ABD1）如果**在设备还没就绪时被写入**，
主机侧 write 会超时；超时之后整条管道永久死掉——之后任何进程打开 COM3
连 b"\\r\\n" 都写不进去，`except` 里连 Ctrl-B 都发不出去。msh 的 `reboot`
也救不回来（USB 控制器状态没被重置），只能**物理按 RESET**。

board_put.py 的失败点就在这：它 open 完立刻盲写 b"\\r\\x03"，
板子还没到 REPL 就直接炸。

所以本脚本的铁律是：
    先只读等 `>>>`（或 90 秒），看到提示符才允许写第一个字节。
而且写入、校验、起跑全在**同一个打开句柄**里做完，中途不 close 不重开——
每一次 close/reopen 都是一次新的赌命。

用法
----
    python tools/board_deploy.py edge-k230d/ai_mix.py            # 写入并起跑
    python tools/board_deploy.py edge-k230d/ai_mix.py --no-run   # 只写入
    python tools/board_deploy.py edge-k230d/ai_mix.py --reboot   # 先让大核 reboot
    python tools/board_deploy.py edge-k230d/ai_mix.py --frames 8000
"""

import argparse
import base64
import os
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import serial  # noqa: E402
import serial.tools.list_ports as list_ports  # noqa: E402

from repl_exec import Repl, BoardTimeout  # noqa: E402

DEV = "COM3"
MSH = "COM5"
BAUD = 115200
CHUNK = 3000
PROMPT_WAIT = 90.0


def log(msg):
    print(msg)
    sys.stdout.flush()


def port_present(dev=DEV):
    return any(p.device == dev for p in list_ports.comports())


def msh_reboot():
    """从大核 msh 发 reboot。注意：这只重启软件，不一定重置 USB 控制器。"""
    log("[0] 从 msh 发 reboot…")
    try:
        s = serial.Serial(MSH, BAUD, timeout=1.0, write_timeout=3)
    except Exception as exc:
        log("    msh 打不开（%s），跳过" % exc)
        return False
    try:
        s.write(b"\r\n")
        time.sleep(0.5)
        s.read(1000)
        s.write(b"reboot\r\n")
        time.sleep(0.8)
    except Exception as exc:
        log("    msh 写失败：%s" % exc)
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass
    log("    reboot 已发出，等 USB 重新枚举…")
    t0 = time.time()
    gone = False
    while time.time() - t0 < 10:
        if not port_present():
            gone = True
            break
        time.sleep(0.2)
    while time.time() - t0 < 60:
        if port_present():
            break
        time.sleep(0.2)
    log("    端口%s回到设备管理器（消失过=%s），用时 %.1fs"
        % ("已" if port_present() else "未", gone, time.time() - t0))
    return True


def open_and_confirm(dev=DEV, wait=PROMPT_WAIT, poke=True, settle=20.0, poke_now=False):
    """等 REPL 提示符。**看到 >>> 之前绝不写入**，只在端口稳定后敲一次回车探活。

    为什么带重连：人工按 RESET 时 USB 会真的掉线，旧句柄立刻失效
    （ClearCommError / PermissionError(13)）。所以这里盯着"设备在不在"，
    掉线就丢句柄重来——不是"读失败就放弃"。

    为什么 poke 要等 settle 秒：刚枚举出来时 mpy 还没起，这时候写进去
    就是踩那个"一写就永久卡死"的坑。等 20 秒端口都安静，才认为它真的
    停在 REPL 上等输入（banner 在没开串口时就已经吐完了，读不到）。

    poke_now=True：打开串口后**立即**发回车探活，不等 settle。适用场景：
    板子已经停在 >>> 等输入（banner 早已吐完），再等 20 秒纯属浪费，
    而且板子长时间没人发字节会进入半静默态。2026-11-16 实测：软重启后
    停着不探活，过一会儿连回车都不回显了，必须立刻探活唤醒。
    """
    log("[1] 等 %s 就绪（最多 %.0f 秒，全程只在稳定后敲一次回车）…" % (dev, wait))
    t0 = time.time()
    ser = None
    buf = b""
    present_since = None
    poked = False
    dropped = 0
    if poke_now:
        settle = 0.0

    while time.time() - t0 < wait:
        if not port_present(dev):
            if ser is not None:
                log("    设备掉线（板子正在重启），丢掉旧句柄等它回来…")
                try:
                    ser.close()
                except Exception:
                    pass
                ser = None
                buf = b""
                poked = False
                dropped += 1
            present_since = None
            time.sleep(0.3)
            continue

        if present_since is None:
            present_since = time.time()

        if ser is None:
            try:
                ser = serial.Serial(dev, BAUD, timeout=0.2, write_timeout=5,
                                    dsrdtr=False, rtscts=False, xonxoff=False)
                buf = b""
                poked = False
                log("    端口已打开，等数据…")
            except Exception:
                time.sleep(0.5)
                continue

        try:
            d = ser.read(4096)
        except Exception:
            # 设备在枚举过程中句柄会失效，静默重来，不打日志刷屏
            try:
                ser.close()
            except Exception:
                pass
            ser = None
            buf = b""
            poked = False
            present_since = None
            time.sleep(0.5)
            continue

        if d:
            buf += d
            if b">>>" in buf[-4000:]:
                # 看到提示符后再等 2.5 秒复查端口还在不在。
                # 为什么要这一步（2026-11-16 实测）：刚上电时先吐一段 banner
                # 带 `>>>`，紧接着 USB 又掉一次重新枚举，写进去第 5 段就 Invalid。
                # 等一会儿再确认，能把"启动中途的假提示符"和"真在等输入"分开。
                time.sleep(2.5)
                if not port_present(dev):
                    log("    提示符后端口又掉了（还在启动），继续等…")
                    try:
                        ser.close()
                    except Exception:
                        pass
                    ser = None
                    buf = b""
                    poked = False
                    present_since = None
                    dropped += 1
                    continue
                log("    看到提示符，用时 %.1fs（收到 %d 字节，重连 %d 次）"
                    % (time.time() - t0, len(buf), dropped))
                return ser

        if (poke and ser is not None and not poked and not buf
                and present_since and time.time() - present_since > settle):
            poked = True
            log("    端口已稳定 %.0f 秒且无输出，敲一次回车探活…" % settle)
            try:
                ser.write(b"\r\n")
            except Exception as exc:
                log("[FATAL] 探活写入就超时，CDC 已卡死，必须物理 RESET：%s" % exc)
                try:
                    ser.close()
                except Exception:
                    pass
                return None
        time.sleep(0.05)

    log("[FATAL] %.0f 秒没等到提示符，最后收到：%r" % (wait, buf[-300:]))
    if ser is not None:
        try:
            ser.close()
        except Exception:
            pass
    return None


def put(r, local, remote):
    with open(local, "rb") as fh:
        raw = fh.read()
    tmp = remote + ".new"
    b64 = base64.b64encode(raw).decode("ascii")
    chunks = [b64[i:i + CHUNK] for i in range(0, len(b64), CHUNK)]
    log("[2] 写入 %s（%d 字节，base64 分 %d 段）…" % (tmp, len(raw), len(chunks)))

    for i, seg in enumerate(chunks):
        mode = "wb" if i == 0 else "ab"
        src = (
            "import binascii\n"
            "f = None\n"
            "try:\n"
            "    f = open(%r, %r)\n"
            "    f.write(binascii.a2b_base64((%r).encode()))\n"
            "finally:\n"
            "    if f is not None:\n"
            "        f.close()\n"
            "print('SEG %s')\n" % (tmp, mode, seg, str(i))
        )
        try:
            out, err = r.exec(src)
        except BoardTimeout as exc:
            log("[TIMEOUT] 第 %d 段失败，已收到 %r" % (i, exc.buf[-300:]))
            return False
        if err.strip():
            log("[board stderr] 第 %d 段：%s" % (i, err.strip()[:400]))
            return False
        if ("SEG %s" % i) not in out:
            log("[怪] 第 %d 段没回执：%r" % (i, out[:200]))
            return False
        if i % 4 == 0 or i == len(chunks) - 1:
            log("    %d/%d" % (i + 1, len(chunks)))

    out, err = r.exec(
        "import os\n"
        "try:\n"
        "    print('SIZE', os.stat(%r)[6])\n"
        "except Exception:\n"
        "    print('SIZE -1')\n" % tmp
    )
    idx = out.find("SIZE ")
    digits = ""
    if idx >= 0:
        for ch in out[idx + 5:]:
            if ch.isdigit():
                digits += ch
            else:
                break
    size = int(digits) if digits else -1
    if size != len(raw):
        log("[FAIL] 板内 %d / 本地 %d 不一致，不覆盖原文件" % (size, len(raw)))
        return False

    out, err = r.exec(
        "import os, gc\n"
        "try:\n"
        "    os.remove(%r)\n"
        "except Exception:\n"
        "    pass\n"
        "gc.collect()\n"
        "try:\n"
        "    os.rename(%r, %r)\n"
        "    print('RENAMED')\n"
        "except Exception as e:\n"
        "    print('RENAME_FAIL', e)\n" % (remote, tmp, remote)
    )
    if "RENAMED" not in out:
        log("[FAIL] 改名失败：%r" % out[-300:])
        return False
    log("    写入完成（%d 字节），原文件已被覆盖" % len(raw))
    return True


def soft_reset(r):
    """发 machine.reset()，把 C 层（sensor/ISP/KPU）状态清干净。

    ★ 这一步不是可选项。**同一个 boot 里第二次起跑，首帧必卡死在 C 层**
    （2026-11-16 实测：deploy3 跑起来后 Ctrl-C，再 deploy4 直接启，
    卡在"开跑"之后、没有一行 [frame] 输出，45 秒后被 STALL 判死）。
    原因是 Ctrl-C 只拆了 Python 侧的对象，sensor 的 VB 池和 KPU 通道
    还挂在 C 里，重新 run() 时抢不到资源就永远阻塞。

    machine.reset() 会重启整个 MicroPython 运行时（含 C 层初始化），
    设备当场消失，所以这里几乎所有异常都是"正常"的，一律吞掉。
    """
    log("[3] 软复位板子（machine.reset），清 C 层残留…")
    try:
        r.enter_raw()
        r.ser.write(b"import machine\nmachine.reset()\n\x04")
    except Exception:
        pass
    try:
        r.ser.close()
    except Exception:
        pass


def wait_reboot(dev=DEV, boot_wait=45.0):
    """等板子重新枚举。撤销 reset 后 USB 会先掉线再回来。"""
    t0 = time.time()
    gone = False
    while time.time() - t0 < 10:
        if not port_present(dev):
            gone = True
            break
        time.sleep(0.2)
    while time.time() - t0 < boot_wait:
        if port_present(dev):
            break
        time.sleep(0.2)
    if not port_present(dev):
        log("[FATAL] 复位后 %.0f 秒端口没回来，需要物理 RESET" % boot_wait)
        return False
    log("    端口已回来（消失过=%s），用时 %.1fs" % (gone, time.time() - t0))
    return True


def write_check(r):
    """起跑前的写入自检：**写一个 \\r\\n 会不会超时**。

    2026-11-16 实测：板子卡住之后，COM3 能 open、能 read（读回 0 字节），
    但第一个 `write()` 就 SerialTimeoutException —— 设备侧 CDC 的接收端
    已经不消费了。这种状态下继续写 28 段 base64，只会在第 1~5 段炸，
    炸出来的还是满屏 traceback，看不出到底是谁的错。

    所以先花 2 秒探一下，把"设备侧 CDC 卡死"和"脚本写错"分开。
    """
    log("[3] 写入自检（发一个回车，看会不会超时）…")
    try:
        r.ser.write(b"\r\n")
    except Exception as exc:
        log("[FATAL] 写入超时：%s" % type(exc).__name__)
        log("        → 设备侧 CDC 已卡死。**按 RESET 没用**（那只重启 CPU，")
        log("          不复位 USB 控制器），必须把 USB-C 数据线拔下来停 3 秒再插回。")
        return False
    buf = b""
    t0 = time.time()
    while time.time() - t0 < 2.0:
        try:
            d = r.ser.read(256)
        except Exception:
            break
        if d:
            buf += d
            if b">>>" in buf:
                log("    回显正常（%d 字节）" % len(buf))
                return True
        time.sleep(0.05)
    log("    [warn] 写进去了但没看到 >>> 回显（%d 字节），继续尝试" % len(buf))
    return True


def build_src(remote, frames):
    return (
        "ns = {'__name__': 'ai_mix_mod'}\n"
        "exec(open(%r).read(), ns)\n"
        "ns['MAX_FRAMES'] = %d\n"
        "ns['_run']()\n" % (remote, frames)
    )


def stream(r, src, timeout, log_path):
    """边收边打印，同时落盘。协议字节随手丢掉。"""
    log("[4] 起跑，日志 -> %s" % log_path)
    r.enter_raw()
    logf = open(log_path, "wb") if log_path else None
    head = True
    seen = False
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
                log("\n[TIMEOUT] %.0fs 到点" % timeout)
                return 2
            n = r.ser.in_waiting
            if n:
                chunk = r.ser.read(n)
                buf += chunk
                last = time.time()
                if logf:
                    logf.write(chunk)
                    logf.flush()
                txt = chunk.replace(b"\x04", b"").decode("utf-8", "replace")
                if head:
                    txt = txt[2:] if txt.startswith("OK") else txt
                    head = False
                if txt:
                    sys.stdout.write(txt)
                    sys.stdout.flush()
                seen = True
                if buf.endswith(b"\x04>"):
                    log("\n[5] 脚本正常结束")
                    return 0
            else:
                if seen and time.time() - last > 45:
                    log("\n[STALL] 45 秒无输出，八成卡进 C 层了")
                    return 3
                time.sleep(0.01)
    finally:
        if logf:
            logf.close()
        r.exit_raw()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("local", help="本地文件，如 edge-k230d/ai_mix.py")
    ap.add_argument("--remote", default="/sdcard/ai_mix.py")
    ap.add_argument("--frames", type=int, default=0, help="MAX_FRAMES，0=不限")
    ap.add_argument("--timeout", type=float, default=3600)
    ap.add_argument("--log", default="data/board_live.log")
    ap.add_argument("--reboot", action="store_true", help="先让大核 reboot")
    ap.add_argument("--no-run", action="store_true", help="只写入，不起跑")
    ap.add_argument("--no-reset", action="store_true",
                    help="跳过软复位（★ 只在刚上电/刚物理 RESET 过时才敢用）")
    ap.add_argument("--no-poke", action="store_true",
                    help="等提示符期间一个字节都不写（配合人工按 RESET）")
    ap.add_argument("--poke-now", action="store_true",
                    help="打开串口后立即发回车探活，不等 settle（板子已停在 >>> 时用）")
    ap.add_argument("--wait", type=float, default=PROMPT_WAIT,
                    help="等提示符最长秒数")
    args = ap.parse_args()

    if args.reboot:
        msh_reboot()
        time.sleep(3.0)

    ser = open_and_confirm(wait=args.wait, poke=not args.no_poke,
                           poke_now=args.poke_now)
    if ser is None:
        return 1

    r = Repl(ser=ser)
    try:
        if not write_check(r):
            return 4
        if not put(r, args.local, args.remote):
            return 2
        if args.no_run:
            log("[3] 按要求只写入，不起跑")
            return 0

        if not args.no_reset:
            soft_reset(r)               # 这里会把 ser 关掉
            r = None
            if not wait_reboot():
                return 1
            ser = open_and_confirm(wait=args.wait, poke=not args.no_poke,
                                   poke_now=args.poke_now)
            if ser is None:
                return 1
            r = Repl(ser=ser)

        return stream(r, build_src(args.remote, args.frames),
                      args.timeout, args.log)
    except BoardTimeout as exc:
        log("[TIMEOUT] %s，收到 %r" % (exc, getattr(exc, "buf", b"")[-400:]))
        return 3
    finally:
        if r is not None:
            r.close()


if __name__ == "__main__":
    sys.exit(main())
