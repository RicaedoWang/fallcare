#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
webhook_sink.py —— 本地假收件人（T-804 的验收工具）

为什么需要它
------------
真通道（企业微信/钉钉群机器人）要一个群、一个 URL，申请要时间。
但"通知链路到底通不通"这件事不该等它——所以先在本地跑一个真 HTTP 服务，
dispatch 往它 POST，它把收到的正文原样打印并落盘。

这样验收结论是硬的：**HTTP 请求真的发出去了、对端真的收到了**，
不是"代码里有个 requests.post 就算做了"。明天把配置里的 URL 换成真群机器人，
同一份 dispatch/notify 一行不用改。

用法
----
    python tools/webhook_sink.py --port 8899
    # 另开一个窗口
    curl -X POST http://127.0.0.1:8899/hook -d "{\"msgtype\":\"text\"}"
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
COUNT = {"n": 0}


def make_handler(log_path: Path):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _drain(self):
            n = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(n) if n else b""

        def do_POST(self):
            raw = self._drain()
            COUNT["n"] += 1
            text = ""
            try:
                payload = json.loads(raw.decode("utf-8", "replace"))
                # 企业微信群机器人格式：{"msgtype":"text","text":{"content":...}}
                text = ((payload.get("text") or {}).get("content")
                        or payload.get("content") or json.dumps(payload, ensure_ascii=False))
            except Exception:
                text = raw.decode("utf-8", "replace")

            stamp = time.strftime("%H:%M:%S")
            print("=" * 66, flush=True)
            print("[%s] 收到第 %d 条  path=%s  bytes=%d" % (stamp, COUNT["n"], self.path, len(raw)),
                  flush=True)
            print(text, flush=True)

            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"ts": int(time.time()), "seq": COUNT["n"],
                                         "path": self.path, "text": text},
                                        ensure_ascii=False) + "\n")
            except Exception:
                pass

            body = json.dumps({"errcode": 0, "errmsg": "ok", "seq": COUNT["n"]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.rstrip("/") in ("", "/health"):
                body = json.dumps({"ok": True, "received": COUNT["n"]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def log_message(self, fmt, *args):
            pass                      # 别把 access log 混进正文

    return Handler


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--log", default=str(ROOT / "data" / "webhook_sink.log"))
    args = ap.parse_args()

    log_path = Path(args.log)
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(log_path))
    print("webhook sink 监听 http://%s:%d/hook  （Ctrl-C 结束）" % (args.host, args.port),
          flush=True)
    print("收到的东西会打印在下面，同时写进 %s" % log_path, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n收工，共收到 %d 条。" % COUNT["n"], flush=True)
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
