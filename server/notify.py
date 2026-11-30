#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
notify.py —— 通知通道适配器（T-804）

为什么单独抽一层
----------------
「给谁发」是业务（dispatch 管），「怎么发出去」是管道（这里管）。
把两者分开之后，演示用企业微信群机器人、生产换短信，改的是这里的一个
adapter，不是 dispatch 的判断逻辑。老师面试时那句"换的是适配器不是逻辑"
能不能站住，就看这一层有没有真的解耦。

当前实现的通道
--------------
  weixin    微信 ClawBot（经 OpenClaw 转发），走个人微信而非企业微信
  webhook   企业微信 / 钉钉 / 飞书群机器人，POST 一个 JSON
  console   写到本地日志，用于没有外网时也能演示"投递成功"
  mock      永远成功，只用于单元验证（不产生外部副作用）

微信通道为什么不是直连
----------------------
微信 ClawBot 是「用户 ↔ 自己部署的 OpenClaw」之间的私密通道，鉴权与会话
全部由 OpenClaw 持有（`~/.openclaw/openclaw-weixin/accounts/*.json` 里的
token + userId）。绕过它去直连微信服务端，等于重写一遍别人的协议。
所以这里把 OpenClaw 当作**通道网关**：适配器只做「调它、读结果、报错」。
好处是微信侧的协议变了我们不用改，坏处是多一层进程开销（实测约 8.8 秒）。

⚠️ 能力边界（汇报时必须说清，别被问穿）
ClawBot 只能推给**账号本人**，其他用户无法添加、无法拉群。
所以本通道的 target 只能是使用者自己的微信 ID；「推给子女/村委」这件事
ClawBot 做不到，需要换成服务号模板消息或短信。

统一约定
--------
每个 adapter 都是 send(target, text, cfg) -> (ok: bool, error: str|None)。
**任何异常都必须被吃掉转成 (False, err)**——投递失败不能把定级入库带崩。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

try:
    import httpx
except Exception:                                   # 没装 httpx 时降级，不影响其它通道
    httpx = None


def _log_line(cfg, record: dict) -> None:
    """所有投递都留一份本地流水，出问题时不用翻控制台。"""
    try:
        p = Path(getattr(cfg, "logs_dir", "logs")) / "notify.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def send_webhook(target: str, text: str, cfg) -> tuple:
    """企业微信群机器人协议。target 就是那条 webhook URL。

    请求体用 {"msgtype":"text","text":{"content": ...}}：
    企业微信、钉钉、飞书三家都认这个近似结构，本地 sink 也能直接收。
    真机上要带图片就先传素材拿 media_id，这周不做——先把文字链路打通。
    """
    if httpx is None:
        return False, "httpx 未安装"
    if not target or not str(target).startswith("http"):
        return False, "webhook 地址非法：%r" % (target,)
    body = {"msgtype": "text", "text": {"content": text}}
    timeout = float(getattr(cfg, "notify_timeout_s", 6.0))
    # BUG-063（2026-11-16 实测）：本机 sink 永远连不上，报错还是两种混着——
    # #149 `WinError 10054 连接被重置`、#151 `HTTP 502 upstream connect failed`。
    # 根因不是 sink 没起（那是第二层），是 httpx 默认 trust_env=True 会吃
    # HTTP_PROXY/HTTPS_PROXY：这台机上它是 http://127.0.0.1:56886（沙箱代理），
    # 于是发往 127.0.0.1:8899 的请求先被代理截走，代理连不上就回 502 / 掐连接。
    # 回环地址必须绕过代理；访问外网真群机器人时仍要沿用系统代理，所以只对本机生效。
    loopback = False
    try:
        loopback = (httpx.URL(target).host or "") in ("127.0.0.1", "localhost", "::1", "0.0.0.0")
    except Exception:
        pass
    try:
        if loopback:
            with httpx.Client(timeout=timeout, trust_env=False) as client:
                r = client.post(target, json=body)
        else:
            r = httpx.post(target, json=body, timeout=timeout)
        if r.status_code // 100 != 2:
            return False, "HTTP %s: %s" % (r.status_code, (r.text or "")[:200])
        # 企业微信即使 HTTP 200 也可能在 body 里报错，必须看 errcode
        try:
            j = r.json()
            if isinstance(j, dict) and j.get("errcode") not in (None, 0):
                return False, "errcode=%s errmsg=%s" % (j.get("errcode"), j.get("errmsg"))
        except Exception:
            pass
        return True, None
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, str(e)[:200])


def send_console(target: str, text: str, cfg) -> tuple:
    """写到 logs/notify.log，无外网也能演示完整链路。"""
    print("[NOTIFY->console] %s\n%s" % (target, text), flush=True)
    return True, None


# --------------------------------------------------------------------------
# 微信 ClawBot（经 OpenClaw 转发）
# --------------------------------------------------------------------------
_OPENCLAW_CACHE = {"cmd": None, "why": ""}


def openclaw_cmd(cfg=None) -> tuple:
    """定位 openclaw 的调用方式，返回 (命令前缀 list, 说明)。

    优先 `node <openclaw.mjs>`，因为 Windows 上 npm 给的是 .ps1/.cmd wrapper，
    subprocess 直接调它们要多绕一层 shell，出错时错误信息也更难读。
    探测结果缓存，避免每条告警都去摸一次文件系统。
    """
    if _OPENCLAW_CACHE["cmd"] is not None:
        return _OPENCLAW_CACHE["cmd"], _OPENCLAW_CACHE["why"]

    # ① 配置显式指定，优先级最高
    node = getattr(cfg, "openclaw_node", "") if cfg else ""
    entry = getattr(cfg, "openclaw_entry", "") if cfg else ""
    if node and entry and Path(node).exists() and Path(entry).exists():
        _OPENCLAW_CACHE.update(cmd=[node, entry], why="配置指定")
        return _OPENCLAW_CACHE["cmd"], _OPENCLAW_CACHE["why"]

    # ② 常见安装位置：npm 全局 node_modules
    cands = []
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        cands.append(Path(appdata) / "npm" / "node_modules" / "openclaw" / "openclaw.mjs")
    home = Path.home()
    cands += [
        home / "AppData" / "Roaming" / "npm" / "node_modules" / "openclaw" / "openclaw.mjs",
        Path("/usr/local/lib/node_modules/openclaw/openclaw.mjs"),
        Path("/usr/lib/node_modules/openclaw/openclaw.mjs"),
    ]
    node_exe = shutil.which("node") or shutil.which("node.exe")
    for c in cands:
        if c.exists() and node_exe:
            _OPENCLAW_CACHE.update(cmd=[node_exe, str(c)], why="自动探测 %s" % c)
            return _OPENCLAW_CACHE["cmd"], _OPENCLAW_CACHE["why"]

    # ③ 最后兜底：PATH 里的 openclaw（可能是 .cmd/.ps1）
    exe = shutil.which("openclaw")
    if exe:
        _OPENCLAW_CACHE.update(cmd=[exe], why="PATH: %s" % exe)
        return _OPENCLAW_CACHE["cmd"], _OPENCLAW_CACHE["why"]

    _OPENCLAW_CACHE.update(cmd=[], why="未找到 openclaw（node=%r）" % (node_exe,))
    return [], _OPENCLAW_CACHE["why"]


def _pick_json(stdout: str) -> dict:
    """从 stdout 里抠出那一段 JSON。

    openclaw 有时会把插件加载日志一起吐到 stdout，直接 json.loads 会炸，
    所以从第一个 '{' 开始找能解析的最长片段。
    """
    s = (stdout or "").strip()
    if not s:
        return {}
    try:
        return json.loads(s)
    except ValueError:
        pass
    start = s.find("{")
    while start >= 0:
        try:
            return json.loads(s[start:])
        except ValueError:
            start = s.find("{", start + 1)
    return {}


def send_weixin(target: str, text: str, cfg) -> tuple:
    """经 OpenClaw 把消息推到个人微信（ClawBot 通道）。

    target 形如 `o9cq...@im.wechat`，是**使用者本人**的微信 ID。
    实测单条耗时约 8.8 秒（node 启动 + 插件加载 1s + gateway 握手 + 微信服务端往返），
    这部分是链路固有成本，压不下去，所以超时给到 20 秒而不是 6 秒。
    """
    target = str(target or "").strip()
    if not target:
        return False, "微信 target 为空"
    if "@" not in target and not target.startswith("wxid_"):
        return False, "微信 target 格式可疑（应为 xxx@im.wechat）：%r" % target
    if not text or not text.strip():
        return False, "消息体为空"

    prefix, why = openclaw_cmd(cfg)
    if not prefix:
        return False, "未找到 openclaw：%s" % why

    channel = getattr(cfg, "weixin_channel", "openclaw-weixin") or "openclaw-weixin"
    timeout = float(getattr(cfg, "weixin_timeout_s", 20.0))
    # Windows 命令行上限 32767，留出参数余量；正常告警远小于这个数
    body = text if len(text) <= 4000 else text[:4000] + "\n…（已截断）"

    cmd = prefix + [
        "message", "send",
        "--channel", channel,
        "--target", target,
        "-m", body,
        "--json",
    ]
    try:
        p = subprocess.run(
            cmd, capture_output=True, timeout=timeout,
            encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        return False, "openclaw 超时 %ss（gateway 没起或在忙）" % timeout
    except FileNotFoundError:
        return False, "openclaw 可执行文件不存在：%s" % prefix[0]
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, str(e)[:200])

    out = p.stdout or ""
    err = p.stderr or ""
    j = _pick_json(out)

    if p.returncode != 0:
        # gateway 没起时最常见的两种报错，给出能直接动手的提示
        hint = ""
        if "gateway closed" in err or "ECONNREFUSED" in err:
            hint = "（Gateway 未运行，先执行：openclaw gateway --port 18789）"
        elif "does not support" in err:
            hint = "（通道名可能不对，用 openclaw channels list 确认）"
        detail = (err or out).strip().replace("\r", " ")[-300:]
        return False, "openclaw 退出码 %d%s：%s" % (p.returncode, hint, detail)

    if j.get("messageId"):
        return True, None
    if j.get("action") == "send":
        # 有些通道不返回 messageId，只要没有 error 字段就算成功
        if j.get("error"):
            return False, "通道报错：%s" % str(j.get("error"))[:200]
        return True, None
    return False, "无法解析 openclaw 返回：%s" % (out or err).strip()[:200]


def send_mock(target: str, text: str, cfg) -> tuple:
    return True, None


CHANNELS = {
    "weixin": send_weixin,
    "webhook": send_webhook,
    "console": send_console,
    "mock": send_mock,
}

# 「发出去 ≠ 送达到」的通道（2026-11-16 实测，BUG-064）
# ------------------------------------------------------------------
# weixin 走 openclaw 网关，网关只回一个 messageId 就 exit 0，**不校验微信侧是否真收到**。
# 实测：账号 token 的 savedAt 停在 2026-06-24（早已失效），`openclaw message send` 仍返回
# {"action":"send","dryRun":false,"messageId":...}、exit 0，而家属微信一条都没收到。
# 所以这类通道的成功态只能记 `submitted`（网关受理），绝不能记 `sent`（已发送）——
# 让界面自己骗自己，汇报时必被问穿。
# webhook / console 是「对端真的回了 2xx / 真的写了日志」，可以算 sent。
RECEIPT_UNCONFIRMED = frozenset({"weixin"})


def success_status(channel: str) -> str:
    """通道发成功后该写什么状态。submitted = 网关受理，无法证明送达。"""
    return "submitted" if (channel or "") in RECEIPT_UNCONFIRMED else "sent"



def send(channel: str, target: str, text: str, cfg) -> tuple:
    """统一出口。返回 (ok, error, latency_ms)。"""
    fn = CHANNELS.get(channel or "console")
    if fn is None:
        return False, "未知通道：%s" % channel, 0
    t0 = time.time()
    try:
        ok, err = fn(target, text, cfg)
    except Exception as e:                       # adapter 自己炸了也不能连累调用方
        ok, err = False, "%s: %s" % (type(e).__name__, str(e)[:200])
    ms = int((time.time() - t0) * 1000)
    _log_line(cfg, {"ts": int(time.time() * 1000), "channel": channel,
                    "target": target, "ok": ok, "error": err, "latency_ms": ms})
    return ok, err, ms
