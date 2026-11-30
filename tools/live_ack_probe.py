# -*- coding: utf-8 -*-
"""A2 真机验证：ACK LIVE 不能被算成坏帧。

背景（BUG-065）
---------------
端侧收到主机的推流开关命令 `LIVE 1` / `LIVE 0` 后，回的是 `ACK LIVE 1`，
不是 `ACK <seq>`。原来的解析器只认 `ACK ` + 十进制数字，于是把它判成坏帧：

    parse_error += 1  ->  yield ("BAD", text)
    Receiver.on_frame 收到 BAD ->  db.bump(session.bad_count)

结果 sessions 表的 bad_count 长期虚高，看板上"坏包率"根本不是链路质量。
2026-11-28 两处都修了（FrameParser + Receiver），但只跑了合成帧序列，
真机没验过。本脚本补这一环。

它做什么
--------
1. 打开真实串口，用 FrameParser 解析板子发来的一切
2. 主动发 LIVE 1 / LIVE 0 / LIVE 1，逼板子回 ACK LIVE
3. 统计 ACKLIVE、BAD、parse_error
4. 通过线：ACKLIVE >= 3、BAD == 0、parse_error == 0

用法
----
    python -u tools/live_ack_probe.py                 # 默认 COM4
    python -u tools/live_ack_probe.py -p COM4 --rounds 3
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import serial  # noqa: E402

from tools.serial_log import FrameParser  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="真机验证 ACK LIVE 不被计为坏帧")
    ap.add_argument("-p", "--port", default="COM4")
    ap.add_argument("-b", "--baud", type=int, default=921600)
    ap.add_argument("--rounds", type=int, default=3, help="LIVE 开/关轮数")
    ap.add_argument("--wait", type=float, default=1.2, help="每轮等待秒数")
    a = ap.parse_args()

    try:
        ser = serial.Serial(a.port, a.baud, timeout=0.2)
    except Exception as e:                                        # noqa: BLE001
        print("打不开 %s：%s" % (a.port, e))
        print("排查：1) 板子是否在跑 ai_mix  2) 后端是否占着这个口  3) 是否 PermissionError(13)")
        return 2

    parser = FrameParser()
    counts = {"ACKLIVE": 0, "BAD": 0, "ACK": 0, "EVT": 0, "FRM": 0, "HBT": 0, "THB": 0, "SNP": 0}
    seen = []

    def drain(seconds: float) -> None:
        t_end = time.time() + seconds
        while time.time() < t_end:
            try:
                chunk = ser.read(4096)
            except Exception as e:                                # noqa: BLE001
                print("  读串口异常：%s" % e)
                return
            if not chunk:
                continue
            for kind, payload in parser.feed(chunk):
                if kind in counts:
                    counts[kind] += 1
                if kind == "ACKLIVE" and len(seen) < 8:
                    seen.append(str(payload))
                elif kind == "BAD" and len(seen) < 8:
                    seen.append("BAD:" + str(payload)[:40])

    print("打开 %s @ %d 8N1" % (a.port, a.baud))
    try:
        print("[1] 先听 3 秒，确认板子在发数据……")
        drain(3.0)
        print("    EVT=%d FRM=%d HBT=%d ACK=%d ACKLIVE=%d BAD=%d"
              % (counts["EVT"], counts["FRM"], counts["HBT"],
                 counts["ACK"], counts["ACKLIVE"], counts["BAD"]))
        if counts["EVT"] == 0 and counts["FRM"] == 0 and counts["HBT"] == 0:
            print("    [warn] 没收到任何端侧数据——板子可能没在跑 ai_mix，"
                  "或串口接错了（COM4=数据口，COM5=控制台）")

        for i in range(1, a.rounds + 1):
            # 注意：端侧匹配的是 b"LIVE1"（无空格），与 server/camera.py:145 一致。
            # 第一次写成 "LIVE 1" 时板子一声不响，因为 `b"LIVE1" in cmd` 匹配不上。
            cmd = b"LIVE1\n" if i % 2 == 1 else b"LIVE0\n"
            print("[2.%d] 发 %-8s 等 %.1f 秒" % (i, cmd.strip().decode(), a.wait))
            ser.write(cmd)
            ser.flush()
            drain(a.wait)

        print("[3] 收尾多听 1 秒")
        drain(1.0)
    finally:
        try:
            ser.close()
        except Exception:                                         # noqa: BLE001
            pass

    print()
    print("=" * 60)
    print("统计")
    print("=" * 60)
    for k in ("EVT", "FRM", "HBT", "THB", "ACK", "ACKLIVE", "BAD"):
        print("  %-8s %d" % (k, counts[k]))
    print("  parse_error %d" % parser.parse_error)
    if seen:
        print("  样例：%s" % seen)

    print()
    ok = counts["ACKLIVE"] >= a.rounds and counts["BAD"] == 0 and parser.parse_error == 0
    print("判定：%s" % ("PASS" if ok else "FAIL"))
    if not ok:
        if counts["ACKLIVE"] < a.rounds:
            print("  原因：ACKLIVE 只收到 %d 条（期望 >= %d）——板子没回，"
                  "确认它在跑且 UART 命令分支可达" % (counts["ACKLIVE"], a.rounds))
        if counts["BAD"] or parser.parse_error:
            print("  原因：仍有 %d 条被判坏帧，看样例里是什么" % (counts["BAD"] or parser.parse_error))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
