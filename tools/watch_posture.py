# -*- coding: utf-8 -*-
"""盯 posture 的 st 时间线，专抓「人躺着但 st 掉回 0」这类隐性失效。

为什么要单独一个脚本：
    /api/camera/status 是一个瞬时快照，人躺在那边你也只能看到"当前"。
    而 BUG-059 的现场是「先 2，几秒后变 0，人其实没起来」——变化过程才是证据。
    手工刷页面永远抓不准那一刻，所以按固定间隔采样，只在 st 或 unc 变化时落一行。

用法：
    python -m tools.watch_posture            # 默认 0.5s 一次，跑 10 分钟
    python -m tools.watch_posture 0.3 1800   # 0.3s 一次，跑 30 分钟
"""
import json
import sys
import time
import urllib.request

BASE = "http://127.0.0.1:8787"


def snap():
    with urllib.request.urlopen(BASE + "/api/camera/status", timeout=3) as r:
        d = json.loads(r.read().decode("utf-8"))
    return d.get("posture") or {}


def main() -> int:
    interval = float(sys.argv[1]) if len(sys.argv) > 1 else 0.5
    duration = float(sys.argv[2]) if len(sys.argv) > 2 else 600.0

    t0 = time.time()
    last_key = None
    seq = 0
    print("[watch] 开始盯 st（%.1fs 一次，最长 %.0fs）" % (interval, duration),
          flush=True)
    while time.time() - t0 < duration:
        try:
            p = snap()
        except Exception as e:
            print("[watch] 拉取失败：%s" % e, flush=True)
            time.sleep(interval)
            continue
        seq += 1
        st = p.get("st")
        unc = p.get("unc") or ""
        # 只在"结论或看不清原因"变化时落行，避免刷屏淹掉真正的跃迁
        key = (st, unc)
        if key != last_key:
            print("[t+%6.1fs] st=%s (%s) trunk=%s wh=%s sc=%s unc=%s age=%ss"
                  % (time.time() - t0, st, p.get("text"),
                     p.get("trunk"), p.get("wh"), p.get("score"),
                     unc or "-", p.get("age_s")), flush=True)
            last_key = key
        time.sleep(interval)
    print("[watch] 结束，共采样 %d 次" % seq, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
