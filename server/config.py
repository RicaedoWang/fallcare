#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
config.py —— FallCare 主机侧统一配置

设计原则
--------
1. 所有可调参数集中在这一个文件，别处不许硬编码。
2. 不引入 python-dotenv，自己解析 .env（就十来行，少一个依赖）。
3. 配置分两层：环境变量 > .env 文件 > 代码默认值。

用法
----
    python -m server.config --check      # 环境自检，六项全绿才开工
    python -m server.config --dump       # 打印当前生效配置（隐去密钥）
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path) -> dict:
    """极简 .env 解析：支持 KEY=VALUE、# 注释、去引号。"""
    if not path.exists():
        return {}
    out = {}
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _env(keys, default=None, dotenv=None):
    """按优先级取配置：环境变量 > .env > 默认值。"""
    for k in keys:
        if k in os.environ and os.environ[k] != "":
            return os.environ[k]
    if dotenv:
        for k in keys:
            if k in dotenv and dotenv[k] != "":
                return dotenv[k]
    return default


@dataclass
class Settings:
    # --- 串口 ---
    serial_port: str = ""          # 空则自动挑第一个非 CanMV 的串口
    serial_baud: int = 921600

    # --- 路径 ---
    data_dir: Path = ROOT / "data"
    logs_dir: Path = ROOT / "logs"

    # --- 模型 ---
    llm_model: str = "deepseek-flash"
    llm_base_url: str = "https://api.deepseek.com"
    api_key: str = ""

    # --- 分级告警阈值 ---
    score_high: float = 0.85       # 高于此值直接告警，不调模型
    score_mid: float = 0.60        # 介于 mid~high 之间送视觉复核
    merge_window_s: int = 300      # 同一 track 在此窗口内合并计数
    # 高置信度确认跌倒不吃合并：同一个人 3 分钟内摔第二次，那是第二起事故，不是噪音
    merge_exempt_high_conf: bool = True

    # --- 防误报（T-805）---
    # 被家属标过"误报"之后，同一轨道在此窗口内不再推同级告警。
    # 10 分钟是权衡：太短等于没隔离，太长会漏掉真事故。
    false_alarm_suppress_s: int = 600
    # 中等置信度区间（score_mid ~ score_high）定级前必须过一次视觉复核。
    mid_band_review: bool = True
    # 静默时段（["23:00","06:00"]）。此时段 L1 提醒只入库不推送；L2 不受限。
    # 档案 data/profile.json 里配 quiet_hours 即可，此处是兜底默认值（默认关闭）。
    quiet_hours: list = field(default_factory=list)

    # --- 延迟投递（B 方案，2026-12-01）---
    # Agent 复核确认「躺在家具上」的 L1，级别照旧是 L1，但通知延后这么久再发。
    # 理由：躺沙发和真摔在级别上分不开（端侧只有一个 fall_score），但在
    # "该不该立刻把家属叫起来看画面"上可以分开——10 分钟后他还在沙发上刷手机，
    # 这条提醒就没有时效价值了。**L2 一律不延迟**（defer 只对 level==1 生效）。
    # 设 0 关闭整个机制，回到即时推送。
    defer_furniture_s: int = 1800

    # --- 服务 ---
    host: str = "127.0.0.1"
    port: int = 8787

    # --- 摄像头（T-818 端侧取流 -> UART -> 主机汇聚）---
    camera_enabled: bool = True     # 关掉则 FRM/SNP 帧直接丢弃，不建 CameraHub
    # 屏幕上的画面到底还是不是"现在"？超过这个秒数没有新帧就判为断流。
    # 3 秒是按 8~10 fps 估的：连丢 25 帧，基本可以确定不是网络抖动而是真断了。
    camera_stale_after: float = 3.0
    # 网页预览帧率上限。UART 供帧就 8~11 fps，前端要更快只是空转。
    camera_max_fps: float = 12.0
    # 抓拍等板子回帧的超时。640x360 q85 约 40~70 KB，@921600 约 0.5 秒，
    # 留 6 秒是给"板子正忙着眼下的帧"留够余量。
    camera_grab_timeout_s: float = 6.0

    # --- 通知投递（T-803 / T-804）---
    # webhook_url 非空时，覆盖 contacts.json 里所有 webhook 型通道的 target。
    # 这样"本地演练用 sink、现场演示用真群机器人"只改一个环境变量，不动代码。
    webhook_url: str = ""
    notify_timeout_s: float = 6.0
    dispatch_enabled: bool = True   # 关掉只落库不投递，用于纯离线回放
    escalate_interval_s: float = 5.0

    # --- 微信 ClawBot 通道（经 OpenClaw 转发）---
    # 通道名对应 `openclaw channels list` 里的那一行，装了插件才叫这个名。
    weixin_channel: str = "openclaw-weixin"
    # 实测单条 8.8 秒（node 启动 + 插件加载 1s + gateway 握手 + 微信服务端往返），
    # 给 20 秒是留出 gateway 冷启动的余量。别按 6 秒那种"本地 HTTP"的量级设。
    weixin_timeout_s: float = 20.0
    # 留空则自动探测；装到非默认位置时才需要显式指定
    openclaw_node: str = ""
    openclaw_entry: str = ""

    # --- 日报（T-806）---
    report_enabled: bool = True     # 定时生成；关掉只留手动 /api/reports/generate
    report_hour: int = 8            # 每天几点生成前一日

    extra: dict = field(default_factory=dict)

    # 派生路径
    @property
    def db_path(self) -> Path:
        return self.data_dir / "fallcare.db"

    @property
    def thumbs_dir(self) -> Path:
        return self.data_dir / "thumbs"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)


def load() -> Settings:
    dotenv = load_dotenv(ROOT / ".env")
    s = Settings()
    s.serial_port = _env(["FALLCARE_PORT"], "", dotenv)
    s.serial_baud = int(_env(["FALLCARE_BAUD"], 921600, dotenv))
    # 数据目录可覆盖：试跑/演示用独立库，别把假数据混进正式台账
    _dd = _env(["FALLCARE_DATA_DIR"], "", dotenv)
    if _dd:
        s.data_dir = Path(_dd) if Path(_dd).is_absolute() else (ROOT / _dd)
        s.logs_dir = s.data_dir / "logs"
    s.llm_model = _env(["FALLCARE_MODEL"], "deepseek-flash", dotenv)
    s.llm_base_url = _env(["FALLCARE_BASE_URL"], "https://api.deepseek.com", dotenv)
    s.api_key = _env(["DEEPSEEK_API_KEY", "FALLCARE_API_KEY"], "", dotenv)
    s.score_high = float(_env(["FALLCARE_SCORE_HIGH"], 0.85, dotenv))
    s.score_mid = float(_env(["FALLCARE_SCORE_MID"], 0.60, dotenv))
    s.port = int(_env(["FALLCARE_HTTP_PORT"], 8787, dotenv))
    s.webhook_url = _env(["FALLCARE_WEBHOOK_URL"], "", dotenv)
    s.notify_timeout_s = float(_env(["FALLCARE_NOTIFY_TIMEOUT"], 6.0, dotenv))
    s.dispatch_enabled = _env(["FALLCARE_DISPATCH"], "1", dotenv) not in ("0", "false", "no")
    # 躺家具信号的 L1 延迟投递秒数。0 = 关闭，回到即时推送。
    s.defer_furniture_s = int(float(_env(["FALLCARE_DEFER_FURNITURE_S"], "1800", dotenv)))
    s.weixin_channel = _env(["FALLCARE_WEIXIN_CHANNEL"], "openclaw-weixin", dotenv)
    s.weixin_timeout_s = float(_env(["FALLCARE_WEIXIN_TIMEOUT"], 20.0, dotenv))
    s.openclaw_node = _env(["FALLCARE_OPENCLAW_NODE"], "", dotenv)
    s.openclaw_entry = _env(["FALLCARE_OPENCLAW_ENTRY"], "", dotenv)
    s.camera_enabled = _env(["FALLCARE_CAMERA"], "1", dotenv) not in ("0", "false", "no")
    s.camera_stale_after = float(_env(["FALLCARE_CAM_STALE"], 3.0, dotenv))
    s.camera_max_fps = float(_env(["FALLCARE_CAM_FPS"], 12.0, dotenv))
    s.camera_grab_timeout_s = float(_env(["FALLCARE_CAM_GRAB_TIMEOUT"], 6.0, dotenv))
    s.report_enabled = _env(["FALLCARE_REPORT"], "1", dotenv) not in ("0", "false", "no")
    s.report_hour = int(float(_env(["FALLCARE_REPORT_HOUR"], 8, dotenv)))
    return s


# --------------------------------------------------------------------------
# 自检
# --------------------------------------------------------------------------
def check() -> int:
    s = load()
    rows = []

    def probe(name, fn):
        try:
            detail = fn()
            rows.append((name, True, detail))
        except Exception as e:
            rows.append((name, False, "%s: %s" % (type(e).__name__, e)))

    def _py():
        return "%d.%d.%d" % sys.version_info[:3]

    def _pyserial():
        import serial
        return getattr(serial, "__version__", "已安装")

    def _fastapi():
        import fastapi
        return fastapi.__version__

    def _langgraph():
        import langgraph
        return getattr(langgraph, "__version__", "已安装")

    def _sqlite():
        import sqlite3
        return sqlite3.sqlite_version

    def _key():
        if not s.api_key:
            raise RuntimeError("未配置 DEEPSEEK_API_KEY")
        return "已配置（长度 %d）" % len(s.api_key)

    probe("Python", _py)
    probe("sqlite3", _sqlite)
    probe("pyserial", _pyserial)
    probe("fastapi", _fastapi)
    probe("langgraph", _langgraph)
    probe("DEEPSEEK_API_KEY", _key)

    print("=" * 62)
    print("FallCare 环境自检")
    print("=" * 62)
    for name, ok, detail in rows:
        print(("  [OK]   " if ok else "  [FAIL] ") + name.ljust(18) + detail)

    # 串口单独列，因为它不算环境失败——回放模式不需要串口
    try:
        from serial.tools import list_ports
        ports = [p.device for p in list_ports.comports()]
    except Exception:
        ports = []
    print("  [ -- ] " + "串口".ljust(18) + (", ".join(ports) if ports else "未发现（回放模式可用）"))

    print("-" * 62)
    print("模型     : %s @ %s" % (s.llm_model, s.llm_base_url))
    print("数据库   : %s" % s.db_path)
    print("阈值     : high=%.2f mid=%.2f 合并窗口=%ds"
          % (s.score_high, s.score_mid, s.merge_window_s))

    failed = [r for r in rows if not r[1]]
    print("-" * 62)
    if failed:
        print("%d 项未通过：%s" % (len(failed), ", ".join(r[0] for r in failed)))
        return 1
    print("六项全绿 ✅")
    return 0


def dump() -> None:
    s = load()
    print("serial_port  =", s.serial_port or "(自动)")
    print("serial_baud  =", s.serial_baud)
    print("llm_model    =", s.llm_model)
    print("llm_base_url =", s.llm_base_url)
    print("api_key      =", ("***" + s.api_key[-4:]) if s.api_key else "(空)")
    print("score_high   =", s.score_high)
    print("score_mid    =", s.score_mid)
    print("db_path      =", s.db_path)
    print("http         = %s:%d" % (s.host, s.port))


def main() -> int:
    ap = argparse.ArgumentParser(description="FallCare 配置与自检")
    ap.add_argument("--check", action="store_true", help="环境自检")
    ap.add_argument("--dump", action="store_true", help="打印生效配置")
    a = ap.parse_args()
    if a.check:
        return check()
    dump()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
