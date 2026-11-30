#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""probe_mini_api.py —— 把微信小程序家属端要用的每一个接口真打一遍。

为什么单独写一个
----------------
小程序页面报错时，开发者工具只会给你一句「request:fail」或者一个空白格，
看不出到底是后端没起、路由写错、还是字段名对不上。这个脚本按
miniprogram/pages/*.js 里实际的调用顺序逐个请求，把状态码、耗时、字节数、
以及关键字段是否齐全都打出来——哪一格空着，问题就在那一格。

两个 base 都测
--------------
127.0.0.1  模拟器走的本地回环
192.168.x  手机真机走的局域网（走不通八成是防火墙 Block 规则，见 README）

用法
----
    python tools/probe_mini_api.py                 # 自动取本机局域网 IP
    python tools/probe_mini_api.py 192.168.86.2    # 指定
"""

import json
import socket
import sys
import time
import urllib.error
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")

PORT = 8787


def lan_ip() -> str:
    """取本机在局域网里的地址。连一个外部地址只为让内核选出出口网卡，不真发包。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("223.5.5.5", 53))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def call(base, path, method="GET", timeout=8):
    url = base + path
    req = urllib.request.Request(url, method=method)
    if method == "POST":
        req.add_header("Content-Type", "application/json")
        req.data = b"{}"
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            ms = (time.perf_counter() - t0) * 1000
            return r.status, ms, len(body), body
    except urllib.error.HTTPError as e:
        ms = (time.perf_counter() - t0) * 1000
        return e.code, ms, 0, e.read()
    except Exception as e:
        ms = (time.perf_counter() - t0) * 1000
        return None, ms, 0, str(e).encode()


def main():
    base_ip = sys.argv[1] if len(sys.argv) > 1 else lan_ip()
    bases = [("127.0.0.1", "http://127.0.0.1:%d" % PORT),
             ("LAN", "http://%s:%d" % (base_ip, PORT))]

    # 先拿一条真实的告警 id / event id，后面才有东西可查
    # /api/alerts 直接返回数组，不是 {"items": [...]} —— 别想当然
    st, _, _, body = call(bases[0][1], "/api/alerts?limit=3")
    alerts = json.loads(body) if st == 200 else []
    aid = alerts[0]["id"] if alerts else None
    eid = alerts[0].get("event_id") if alerts else None

    cases = [
        ("健康检查", "/api/health"),
        ("摄像头状态", "/api/camera/status"),
        ("最新画面", "/api/camera/latest.jpg"),
        ("告警列表", "/api/alerts?limit=100"),
        ("告警详情", "/api/alerts/%s" % aid if aid else None),
        ("投递记录", "/api/alerts/%s/deliveries" % aid if aid else None),
        ("事件详情", "/api/events/%s" % eid if eid else None),
        ("日报最新", "/api/reports/latest?period=day"),
        ("统计", "/api/stats"),
        ("会话", "/api/sessions"),
    ]

    print("本机 LAN IP = %s" % base_ip)
    print("=" * 78)

    for label, host_base in bases:
        print("\n[%s] %s" % (label, host_base))
        print("-" * 78)
        print("%-12s %-40s %5s %8s %9s" % ("项", "路径", "码", "耗时ms", "字节"))
        for name, path in cases:
            if not path:
                print("%-12s %-40s %5s" % (name, "(缺 id，跳过)", "-"))
                continue
            st, ms, n, body = call(host_base, path)
            code = str(st) if st else "FAIL"
            p = path if len(path) <= 40 else path[:37] + "..."
            print("%-12s %-40s %5s %8.1f %9d" % (name, p, code, ms, n))
        print()

    # 关键字段核对：只看模拟器那份，避免刷屏
    print("=" * 78)
    print("字段核对（小程序读的键都在不在）")
    print("-" * 78)

    st, _, _, body = call(bases[0][1], "/api/camera/status")
    if st == 200:
        cam = json.loads(body)
        need = ["enabled", "live", "fps", "latest_seq", "latest_bytes", "frames"]
        miss = [k for k in need if k not in cam]
        print("camera/status  live=%s fps=%s seq=%s bytes=%s 缺字段=%s"
              % (cam.get("live"), cam.get("fps"), cam.get("latest_seq"),
                 cam.get("latest_bytes"), miss or "无"))

    st, _, _, body = call(bases[0][1], "/api/alerts?limit=100")
    if st == 200:
        items = json.loads(body)
        print("alerts        本页 %d 条（数组直接返回，无 total 字段）" % len(items))
        if items:
            a = items[0]
            need = ["id", "event_id", "rule_id", "level", "reason", "created_at"]
            miss = [k for k in need if k not in a]
            print("alerts[0]     id=%s level=%s rule_id=%s 缺字段=%s"
                  % (a.get("id"), a.get("level"), a.get("rule_id"), miss or "无"))

    if aid:
        st, _, _, body = call(bases[0][1], "/api/alerts/%s" % aid)
        if st == 200:
            a = json.loads(body)
            print("alerts/%s    rule_id=%s rule_why=%s"
                  % (aid, a.get("rule_id"), (a.get("rule_why") or "")[:24] + "..."))
        else:
            print("alerts/%s    取不到（%s）" % (aid, st))

    st, _, _, body = call(bases[0][1], "/api/reports/latest?period=day")
    if st == 200:
        r = json.loads(body)
        keys = list(r.keys())[:8]
        print("reports/latest 字段=%s" % keys)


if __name__ == "__main__":
    main()
