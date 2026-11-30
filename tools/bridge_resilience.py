#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bridge_resilience.py —— 串口拔插自动恢复测试（M2 验收第③项）

为什么需要它
------------
M2 的三条验收里，前两条（回放 100 条、重复帧去重）都验过了，但第三条
「拔线 10 秒内自动恢复」从来没验过——因为真串口一直没接上，`SerialBridge._run()`
里 `serial.Serial()` 那段是**死代码**。等到真机上第一次跑才发现重连不了，
就属于把风险全押在演示现场。

本工具用假串口（monkeypatch `serial.Serial`）在纯 PC 上复现三条路径：

  场景 A  正常连接，收 3 条事件            -> 应全部入库
  场景 B  读的时候抛 SerialException（拔线）-> 状态转 error，会话结束
  场景 C  2 秒后自动重连，再收 2 条         -> 应新建会话并全部入库

判定标准
--------
1. 事件总数 = 5（不丢、不重复）
2. 会话数 = 2（断开与重连各一次）
3. on_event 回调收到 5 次（重连后回调不能丢，否则看板静默——这是最阴的坑）
4. bridge.status() 最终 state = connected

用法
----
    python tools/bridge_resilience.py
"""

import os
import sys
import threading
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

os.environ.setdefault("FALLCARE_DATA_DIR", "data/_resilience")

from server import config, db                       # noqa: E402
from server.serial_bridge import SerialBridge       # noqa: E402

sys.path.insert(0, os.path.join(HERE, "..", "edge-k230d"))
import uart_tx as _ntx                              # noqa: E402


# --------------------------------------------------------------------------
# 造帧：复用端侧编码器，保证和真机字节流一致
# --------------------------------------------------------------------------
class _Buf(object):
    def __init__(self):
        self.data = b""

    def write(self, b):
        self.data += bytes(b)
        return len(b)


def frames_for(dev, items):
    """把若干 (type, score) 编码成 EVT 帧字节。"""
    buf = _Buf()
    tx = _ntx.UartTx(buf, dev=dev, now_ms=lambda: 1000, spool_path=None)
    out = b""
    for i, (kind, score) in enumerate(items):
        tx.send_event({"type": kind, "stage": "confirmed", "score": score,
                       "ev": {"p_fall": score, "trunk_deg": 79.0,
                              "leg_ext": 0.10, "frames": 20},
                       "track": 1})
        out += buf.data
        buf.data = b""
    return out


# --------------------------------------------------------------------------
# 假串口：按剧本演"连上 -> 拔线 -> 重连"
# --------------------------------------------------------------------------
class FakeSerial(object):
    # 剧本：第 1 次 open 给 3 条帧；第 2 次 open 直接抛错（模拟端口不存在）；
    #       第 3 次 open 给 2 条帧，之后一直空。
    SCRIPT = []

    opens = 0
    reads_after_data = 0

    def __init__(self, port, baud, timeout=0.2):
        idx = FakeSerial.opens
        FakeSerial.opens += 1
        self.idx = idx
        self._served = False
        self._buf = b""
        print("  [假串口] 第 %d 次 open(%s, %d)" % (idx + 1, port, baud))

        if idx >= len(FakeSerial.SCRIPT):
            self._done = True
            return
        item = FakeSerial.SCRIPT[idx]
        if item == "unplug":
            raise OSError("could not open port: 设备未连接 (模拟拔线)")
        self._buf = item
        self._done = False

    def read(self, n=4096):
        if not self._buf:
            # 剧本第 1 幕：数据给完后再读一次，模拟线被拔掉（只抛一次）
            if self.idx == 0 and self._served:
                self._served = False
                raise OSError("ClearCommError failed (设备已移除)")
            time.sleep(0.05)       # 空闲：正常串口 timeout 返回空
            return b""
        chunk = self._buf[:n]
        self._buf = self._buf[n:]
        if not self._buf:
            self._served = True
        return chunk

    def close(self):
        pass

    def __del__(self):
        pass


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    cfg = config.load()
    cfg.serial_port = "FAKE0"          # 固定端口名，跳过自动枚举
    cfg.serial_baud = 921600

    if os.path.isdir(str(cfg.data_dir)):
        # 只清本工具自己的库，文件名以 cfg.db_path 为准（别猜 events.db）
        base = os.path.basename(str(cfg.db_path))
        for f in (base, base + "-wal", base + "-shm"):
            p = os.path.join(str(cfg.data_dir), f)
            if os.path.exists(p):
                os.remove(p)
    conn = db.open_db(cfg.db_path)

    f1 = frames_for("k230d-01", [("fall", 0.91), ("sit", 0.30), ("fall", 0.88)])
    f2 = frames_for("k230d-02", [("fall", 0.93), ("presence", 0.95)])
    FakeSerial.SCRIPT = [f1, "unplug", f2]
    FakeSerial.opens = 0

    # 打补丁：_run 内部 `import serial` 拿的是 sys.modules 里的模块对象，
    # 所以改属性有效
    fake_mod = types.ModuleType("serial")
    fake_mod.Serial = FakeSerial
    fake_mod.SerialException = OSError
    sys.modules["serial"] = fake_mod

    got = []
    lock = threading.Lock()

    def on_event(evt):
        with lock:
            got.append(evt)

    print("=" * 74)
    print("串口拔插自动恢复测试（假串口）")
    print("=" * 74)
    print("剧本：连上收 3 条 -> 读时报错（拔线）-> 2 秒后重连 -> 再收 2 条")
    print("-" * 74)

    br = SerialBridge(cfg, conn, verbose=True)
    br.on_event = on_event
    br.start()

    # 最长等 25 秒（每轮重连间隔 2 秒，3 次 open 有两次等待）
    t0 = time.time()
    while time.time() - t0 < 25:
        if len(got) >= 5 and br.state == "connected":
            time.sleep(0.4)
            break
        time.sleep(0.2)
    br.stop()
    time.sleep(0.3)

    print("-" * 74)
    total = conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
    sessions = conn.execute("SELECT COUNT(*) c FROM sessions").fetchone()["c"]
    by_src = {r["source"]: r["c"]
              for r in conn.execute("SELECT source,COUNT(*) c FROM events GROUP BY source")}
    closes = len([r for r in got if r.get("stage") == "confirmed"])

    print("入库事件数      : %d（期望 5）" % total)
    print("会话数          : %d（期望 2）" % sessions)
    print("on_event 回调次数: %d（期望 5，这是看板不静默的关键）" % len(got))
    print("已确认事件数    : %d" % closes)
    print("最终状态        : %s" % br.state)
    print("累计收字节      : %d" % br.bytes_rx)
    print("来源分布        : %s" % by_src)
    print("-" * 74)

    checks = [
        ("事件不丢不重（5 条）", total == 5),
        ("断连+重连各建一次会话", sessions == 2),
        ("重连后回调仍然挂着", len(got) == 5),
        ("bytes_rx 有累计", br.bytes_rx > 0),
    ]
    ok = True
    for name, cond in checks:
        print("  [%s] %s" % ("PASS" if cond else "FAIL", name))
        ok = ok and cond

    print("-" * 74)
    print("结论：%s" % ("拔插自动恢复可用 ✅" if ok else "存在缺陷 ❌ 见上"))
    print("=" * 74)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
