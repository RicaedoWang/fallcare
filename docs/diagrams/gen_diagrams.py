# -*- coding: utf-8 -*-
"""生成 FallCare 技术架构图 / 代码地图 / 全流程时序图（纯 SVG，无外部依赖）。

为什么用脚本画而不是手写 SVG：
  40+ 个节点手写坐标必错位，改一处要重新排整张图。脚本化之后
  行号、节点位置都来自同一份数据结构，改代码行号只改上面的常量。

用法：
    python docs/diagrams/gen_diagrams.py
产物：
    docs/diagrams/01-技术架构图.svg
    docs/diagrams/02-代码地图.svg
    docs/diagrams/03-全流程时序.svg
"""

import os
from pathlib import Path

OUT = Path(__file__).resolve().parent

FONT = "'Microsoft YaHei','PingFang SC','Hiragino Sans GB','Noto Sans CJK SC',sans-serif"
MONO = "'Cascadia Mono','Consolas','SF Mono',monospace"

# 配色（浅色底，适合打印/截图进汇报）
INK = "#0f172a"
INK2 = "#334155"
MUTED = "#64748b"
LINE = "#cbd5e1"
BG = "#ffffff"

C_EDGE = "#0e7490"
C_EDGE_BG = "#ecfeff"
C_HOST = "#4338ca"
C_HOST_BG = "#eef2ff"
C_APP = "#b45309"
C_APP_BG = "#fffbeb"
C_STORE = "#334155"
C_STORE_BG = "#f1f5f9"
C_RISK = "#b91c1c"
C_RISK_BG = "#fef2f2"
C_OK = "#15803d"
C_OK_BG = "#f0fdf4"
C_WARN = "#a16207"


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


class SVG:
    def __init__(self, w, h):
        self.w, self.h = w, h
        self.buf = []

    def add(self, s):
        self.buf.append(s)

    def rect(self, x, y, w, h, fill="#fff", stroke=LINE, rx=8, sw=1.2, dash=None, op=1):
        d = ' stroke-dasharray="%s"' % dash if dash else ""
        self.add('<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" rx="%s" '
                 'fill="%s" stroke="%s" stroke-width="%s"%s opacity="%s"/>'
                 % (x, y, w, h, rx, fill, stroke, sw, d, op))

    def text(self, x, y, s, size=12, fill=INK, anchor="start", weight="normal",
             family=FONT, lh=None, op=1, style=""):
        """多行文本：s 里用 \\n 分行。"""
        lines = str(s).split("\n")
        lh = lh or size * 1.42
        for i, line in enumerate(lines):
            self.add('<text x="%.1f" y="%.1f" font-family="%s" font-size="%s" '
                     'fill="%s" text-anchor="%s" font-weight="%s" opacity="%s" %s>%s</text>'
                     % (x, y + i * lh, family, size, fill, anchor, weight, op, style, esc(line)))

    def line(self, x1, y1, x2, y2, stroke=LINE, sw=1.2, dash=None):
        d = ' stroke-dasharray="%s"' % dash if dash else ""
        self.add('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" stroke="%s" '
                 'stroke-width="%s"%s/>' % (x1, y1, x2, y2, stroke, sw, d))

    def arrow(self, x1, y1, x2, y2, stroke=MUTED, sw=2.0, dash=None, marker="arr"):
        d = ' stroke-dasharray="%s"' % dash if dash else ""
        self.add('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" stroke="%s" '
                 'stroke-width="%s" marker-end="url(#%s)"%s/>'
                 % (x1, y1, x2, y2, stroke, sw, marker, d))

    def path(self, d, stroke=MUTED, sw=2.0, fill="none", dash=None, marker=None):
        da = ' stroke-dasharray="%s"' % dash if dash else ""
        mk = ' marker-end="url(#%s)"' % marker if marker else ""
        self.add('<path d="%s" fill="%s" stroke="%s" stroke-width="%s"%s%s/>'
                 % (d, fill, stroke, sw, da, mk))

    def badge(self, x, y, s, fill, width=None):
        w = width or (len(s) * 7.2 + 14)
        self.rect(x, y, w, 18, fill=fill, stroke=fill, rx=9, sw=0)
        self.text(x + w / 2, y + 13, s, size=9.5, fill="#fff", anchor="middle", weight="600")

    def render(self, title):
        head = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" '
            'viewBox="0 0 %d %d" role="img" aria-label="%s">\n'
            '<title>%s</title>\n'
            '<defs>\n'
            '  <marker id="arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
            'markerHeight="7" orient="auto-start-reverse">'
            '<path d="M0,0 L10,5 L0,10 z" fill="%s"/></marker>\n'
            '  <marker id="arrB" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
            'markerHeight="7" orient="auto-start-reverse">'
            '<path d="M0,0 L10,5 L0,10 z" fill="%s"/></marker>\n'
            '  <marker id="arrG" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
            'markerHeight="7" orient="auto-start-reverse">'
            '<path d="M0,0 L10,5 L0,10 z" fill="%s"/></marker>\n'
            '</defs>\n'
            '<rect width="%d" height="%d" fill="%s"/>\n'
            % (self.w, self.h, self.w, self.h, esc(title), esc(title),
               MUTED, C_HOST, C_OK, self.w, self.h, BG)
        )
        return head + "\n".join(self.buf) + "\n</svg>\n"

    def save(self, name, title):
        p = OUT / name
        p.write_text(self.render(title), encoding="utf-8")
        print("wrote", p.name, len(p.read_bytes()), "bytes")


# ===========================================================================
# 图 1 · 技术架构
# ===========================================================================
def fig_architecture():
    """技术架构图。

    布局原则：所有方块高度由「行数 × 行距」算出来，不写死。
    第一版写死高度，最后一行全贴在框底被切掉——这种图发给别人是要被笑的。
    面板高度取三列最大值，保证底边齐平。
    """
    SIZE, LH, GAP = 10.5, 17.5, 11
    PADX = 16

    def bh(n, tpad=34):
        """块高：标题 18 + n 行正文 + 底部留白。"""
        return tpad + n * LH + 6

    # ---------------- ① 端侧 ----------------
    P1_BLOCKS = [
        ("Sensor 双通道 ISP（格式互斥）", [
            "chn0 640×480 RGB565 → JPEG / 上屏",
            "chn1 640×360 RGBP888 → KPU（必须 360）",
            "板载 ISP 参数不可调，画质靠环境光",
        ], C_EDGE),
        ("KPU 模型（常驻 MMZ）", [
            "pose 3.6 MB / 42 ms · 17 关键点",
            "falldown 43 ms · 跌倒框与分数",
            "face_det + face_rec（库空则不加载）",
        ], C_EDGE),
        ("端侧判定状态机", [
            "NORMAL → SUSPECTED → CONFIRMED",
            "lie_ok + trunk_deg ≥ 45° + 锁存 60 s",
            "半身 / 太远 → 整段跳过，静默",
            "不满足 → uncertain 上报，只当线索",
        ], C_EDGE),
        ("一次真摔端侧做了什么（实测 ev1265）", [
            "直立态被记住：UPRIGHT_KEEP_MS = 4 s 内竖过",
            "falldown 出框 + score ≥ 0.35 → 转疑似",
            "6 帧窗内 4 帧 wh > 1.30 → 建躺地锁存",
            "立刻发 EVT confirmed，锁定态维持 29 s",
        ], C_EDGE),
        ("上行编码（事件驱动）", [
            "EVT 事件帧 · THB 缩略图",
            "HBT 心跳（st / trunk / fps）",
            "FRM 预览 · SNP 抓拍（不入事件表）",
        ], C_EDGE),
        ("下行指令（同一条 UART）", [
            "LIVE1 / LIVE0 开关推流 → ACK",
            "RST 复位 · ACK 重传确认",
        ], C_EDGE),
        ("板载屏 ST7701 640×480", [
            "本地叠加 NORMAL / FALL（英文，无字库）",
        ], C_EDGE),
        ("端侧日志速读（演示最常被问）", [
            "st=0 正常 · st=1 疑似 · st=2 确认",
            "wh 框高宽比 · deg 躯干角 · 可信=lie_credible",
            "deg 空值 = 没算出来，不等于角度大",
        ], C_EDGE),
        ("端侧为什么默认不推流", [
            "视频不出户，只传事件前后 3 s 的帧",
            "无人看时不编码，把 UART 时间还给推理",
            "断网仍能判定，数据留在本地库",
        ], C_EDGE),
        ("端侧能力边界（最容易被忽略）", [
            "只在全身入画 + 框高 ≥ 80 px 时判定",
            "半身时整段静默 —— 日志 st=0 看着「正常」，其实没在看",
            "ISP 参数一个都调不了，画质只能靠环境光",
            "每轮必须整板复位，绝不加 --no-reset",
        ], C_RISK),
    ]

    # ---------------- ② 主机：A 接入 ----------------
    A_ROW1 = [
        ("SerialBridge", ["后台线程 · 拔线自动重连",
                          "reset() 丢掉旧会话帧",
                          "on_event / on_hbt 回调"], C_HOST),
        ("FrameParser", ["EVT / THB / HBT",
                         "FRM / SNP / BAD",
                         "与 tools 共用同一份"], C_HOST),
    ]
    A_RECEIVER = ("Receiver · 按类型分流", [
        "EVT → events 表（seq 去重，重传只记一次）",
        "THB → data/thumbs/{sid}_{seq}.jpg",
        "HBT → CameraHub.set_ai_state（实时姿态权威源）",
        "BAD → bad_count 计数，不逐条打日志（会饿死 HTTP 线程）",
    ], C_HOST)
    A_CAM = ("CameraHub · 内存环形缓冲（200 帧 ≈ 40 s ≈ 1.5 MB）", [
        "FRM 只留最新一帧 → MJPEG 分发；无人看时不推流，把带宽还给推理",
        "capture_event(stage)：confirmed/suspected 前 3 s、uncertain 前 6 s，绝不回 40 s",
        "onset 不瞬时清零（ONSET_HOLD 120 s）→ 回放只含「疑似 → 跌倒」这一段",
    ], C_HOST)

    # ---------------- ② 主机：B 判定 ----------------
    B_ROW1 = [
        ("risk.classify() · 规则先行", [
            "12 条规则，先到先得，首个命中即返回",
            "L2 一律要求 stage = confirmed",
            "temporal 判据 = trunk_deg ≥ 45",
            "JSON 规则表按 mtime 热加载",
        ], C_HOST),
        ("review · 多帧视觉复核", [
            "最多 5 帧，带相对时间，看过程不看单张",
            "返回 verdict / confidence / trajectory",
            "OpenAI 兼容协议 → DeepSeek",
            "5 帧 2.7 s，比单图 3.8 s 还快",
        ], C_HOST),
    ]
    B_AGENT = ("agent · LangChain create_agent + DeepSeek", [
        "五工具：read_event / read_history / read_profile / inspect_image / finalize",
        "职责是「裁定要不要惊动人」，不是重新看图判倒没倒",
        "fast-path：confirmed 且 score ≥ 0.55 → 不问模型，秒级 L2",
        "模型挂掉 → rule-fallback，永远有输出",
    ], C_HOST)
    B_GATE = ("裁决闸 · 四道门", [
        "① 规则是下限：模型压级必须给出 not_fall 的证据",
        "② 时序 hold：trunk ≥ 45° → 单帧 not_fall 不许压级",
        "③ suspected 封顶 L1：端侧没确认，主机不许替它发 L2",
        "④ uncertain 封顶 L1：不许凭模糊画面拍板",
        "无截图的 uncertain 直接不问模型——问了就是让它猜",
    ], C_RISK)
    B_EMIT = ("_emit_alert() · 落库前整形", [
        "同类合并：同 track 只留一条，级别只升不降；排除 L0 占位",
        "静默时段 / 误报抑制 / L0 也落 alerts（level=0, channel=none）",
    ], C_HOST)

    # ---------------- ② 主机：C 投递与服务 ----------------
    C_ROW1 = [
        ("dispatch · 预案与升级", [
            "playbook → 层级 child / doctor / community",
            "每条投递带 deadline，超时每 5 s 升层",
            "文案：住户 / 时间 / 判定 / 建议 / 链接",
            "到顶无人确认 → 记「已到最高层级」",
        ], C_HOST),
        ("notify · 四通道", [
            "webhook POST JSON（企微/钉钉/飞书通用）",
            "weixin 走 openclaw：只有 messageId",
            "回环 trust_env=False，绕开系统代理",
            "无回执通道 → 成功只记 submitted",
        ], C_HOST),
    ]
    C_ROW2 = [
        ("FastAPI 接口", [
            "REST 28 端点（事件/告警/相机/日报）",
            "WebSocket /ws 实时推送",
            "MJPEG /api/camera/stream 长连接",
        ], C_HOST),
        ("report · 日报", [
            "每天 08:00 生成前一天",
            "指标：事件/告警/响应/投递/复核",
            "摘要数字必须能在指标里找到",
        ], C_HOST),
    ]

    # ---------------- ③ 家属端 ----------------
    P3_BLOCKS = [
        ("微信小程序（三页）", [
            "pages/alerts · 列表 + 20 s 轮询 /api/alerts",
            "pages/detail · 13 张叠层切 opacity 回放（不用 video）",
            "pages/report · 日报 /api/reports/latest",
            "utils/api.js · wx.request 封装，LAN_BASE :8787",
        ], C_APP),
        ("Web 看板（四页）", [
            "index.html · 实时事件 + 告警 + WS（投屏主界面）",
            "live.html · 实时画面（MJPEG 长连接）",
            "replay.html · 事件回放（前后帧 + 时间角标）",
            "preview.html · 抓拍预览与联调",
        ], C_APP),
        ("三种取数方式（别混）", [
            "拉取 GET /api/alerts · 小程序 20 s 一次",
            "推送 WS /ws · Web 看板实时",
            "视频 GET /api/camera/stream · MJPEG multipart",
            "关掉开发者工具 → 小程序什么都收不到",
        ], C_APP),
        ("家属实际看到的字段", [
            "level / reason（一句话结论）",
            "抓拍图 + 前后帧回放（frames_json）",
            "投递状态：sent 绿 / submitted 灰（网关受理）",
            "误报标记 · 我已知晓（POST /ack）",
        ], C_APP),
        ("接口速查", [
            "GET /api/alerts · /api/events · /api/events/{id}",
            "GET /api/events/{id}/frame/{idx} · /thumb",
            "GET /api/camera/status · /latest.jpg · /stream",
            "POST /api/alerts/{id}/ack · /false-alarm",
        ], C_APP),
        ("家属收到一条告警会做什么", [
            "看抓拍 → 看前后帧回放 → 需要时开实时画面",
            "确认（ack）/ 标误报（false-alarm，可写备注）",
            "两小时后仍没确认 → dispatch 升级下一位联系人",
        ], C_APP),
        ("为什么必须家属点确认", [
            "系统不替家属说「人没事」，只给证据和级别",
            "误报标记回流当负样本，用来调规则不让它白学",
        ], C_APP),
        ("已知限制（汇报前必须标「未验证」）", [
            "跌倒没有 precision / recall，1 人几次动作不够算",
            "人脸识别库仍空，识别链路一次都没验收",
            "小程序只过语法检查，真机没跑过",
            "躺床/沙发 60 s 以上是否掉锁存未测",
            "时序阈值 15 s 只有单个真摔样本校准",
        ], C_APP),
        ("数据不出户（合规口径）", [
            "视频不上云：只在局域网内传，主机与板子同网",
            "视觉复核只发 5 帧 JPEG 给模型 API，不发视频流",
            "人脸特征只在本地 .bin，投诉/调阅不出机器",
        ], C_APP),
        ("演示前必做", [
            "双击 启动全链路.bat（后端 + triage + sink 三窗口）",
            "确认 board 的 fps 与后端 seq 在涨，bad=0",
            "守护进程没起 → 告警不会自动生成（首要排查项）",
            "打开 web/index.html 投屏，小程序只在开发者工具里",
        ], C_APP),
    ]

    # ---------------- 先算高度 ----------------
    a_h = 22 + bh(3) + GAP + bh(4) + 10
    b_h = 22 + bh(4) + GAP + bh(4) + GAP + bh(5) + GAP + bh(2) + 10
    c_h = 22 + bh(4) + GAP + bh(4) + 10
    d_h = 22 + 3 * 17 + 22
    # 高度一律按「内容真实占用」算：内容起点 156 = TOP(100) + 56，面板底 = 内容底 + 24。
    # 早先这里的 +158 / +14 是拍出来的，加块就溢出，改成显式相加。
    BAR_H = 34 + 5 * 16 + 34            # 单帧成本条形图（5 条 + 标题 + 尾注）
    OFF, PADB = 56, 24
    p1_h = (OFF + sum(bh(len(b[1])) for b in P1_BLOCKS) + GAP * (len(P1_BLOCKS) - 1)
            + BAR_H + GAP * 2 + PADB)
    p2_h = OFF + a_h + b_h + c_h + d_h + PADB
    p3_h = (OFF + sum(bh(len(b[1])) for b in P3_BLOCKS) + GAP * (len(P3_BLOCKS) - 1) + PADB)

    body_h = max(p1_h, p2_h, p3_h)
    TOP, P1X, P1W = 100, 20, 356
    P2X, P2W = 436, 636
    P3X, P3W = 1116, 384
    BOT = TOP + body_h

    legend_h = 152
    H = BOT + 20 + legend_h + 46

    s = SVG(1520, H)
    s.text(28, 48, "FallCare 端云协同家庭看护系统 · 技术架构", size=25, weight="700")
    s.text(28, 76, "端侧三模型初筛  →  UART 921600  →  主机规则 + 大模型裁定  →  家属端告警与回放",
           size=13, fill=MUTED)

    # ---------------- 面板底框 ----------------
    for (px, pw, col) in ((P1X, P1W, C_EDGE), (P2X, P2W, C_HOST), (P3X, P3W, C_APP)):
        s.rect(px, TOP, pw, body_h, fill="#ffffff", stroke=col, rx=12, sw=1.6)

    s.text(P1X + PADX, 128, "① 端侧 · K230D（MicroPython）", size=14, fill=C_EDGE, weight="700")
    s.text(P1X + PADX, 147, "5.0 fps · 三模型常驻 · 堆 3.8 MB 不降", size=9.2, fill=MUTED)
    s.text(P2X + PADX, 128, "② 主机 · FastAPI 中台（Python 3.12）", size=14, fill=C_HOST, weight="700")
    s.text(P2X + PADX, 147, "8787 · SQLite 单写者 · 串口线程 + HTTP 线程", size=9.2, fill=MUTED)
    s.text(P3X + PADX, 128, "③ 家属端 + 通知出口", size=14, fill=C_APP, weight="700")
    s.text(P3X + PADX, 147, "小程序轮询 20 s · Web Socket · MJPEG", size=9.2, fill=MUTED)

    # ---------------- 画块工具 ----------------
    def draw_block(x, y, w, title, lines, col, bg=None, tsize=10.8, lsize=SIZE,
                   lh=LH, border=None):
        bg = bg or "#ffffff"
        h = 34 + len(lines) * lh + 6
        s.rect(x, y, w, h, fill=bg, stroke=border or col, rx=7, sw=1.1)
        s.text(x + 9, y + 18, title, size=tsize, fill=col, weight="700")
        for i, line in enumerate(lines):
            s.text(x + 9, y + 33 + i * lh, line, size=lsize, fill=INK2, lh=lh)
        return h

    def draw_stack(x, y, w, blocks, gap=GAP):
        for title, lines, col in blocks:
            h = draw_block(x, y, w, title, lines, col,
                           bg=(C_EDGE_BG if col == C_EDGE else C_HOST_BG))
            y += h + gap
        return y - gap

    # ---------------- P1 ----------------
    x1 = P1X + PADX
    w1 = P1W - PADX * 2
    y = 156
    for title, lines, col in P1_BLOCKS[:3]:
        y += draw_block(x1, y, w1, title, lines, col, bg=C_EDGE_BG) + GAP

    # 单帧成本条形图（固定块）
    bars = [("pose", 42, "#0891b2"), ("falldown", 43, "#0e7490"),
            ("face", 10, "#22d3ee"), ("JPEG", 36, "#67e8f9"), ("UART", 155, C_RISK)]
    bar_h = BAR_H
    s.rect(x1, y, w1, bar_h, fill="#f8fafc", stroke=LINE, rx=7, sw=1)
    s.text(x1 + 9, y + 18, "单帧成本实测（合计 ≈144 ms / 帧）", size=10.8, fill=INK, weight="700")
    by = y + 28
    for name, ms, col in bars:
        s.text(x1 + 9, by + 9, name, size=8.6, fill=INK2)
        bw = ms * 1.05
        s.rect(x1 + 66, by, max(bw, 3), 9, fill=col, stroke=col, rx=2, sw=0)
        s.text(x1 + 70 + max(bw, 3), by + 8, "%d ms" % ms, size=8.2, fill=MUTED)
        by += 16
    s.text(x1 + 9, y + bar_h - 16, "UART 占 66% —— 真瓶颈不在推理，在传图", size=8.8, fill=C_RISK)
    y += bar_h + GAP

    for title, lines, col in P1_BLOCKS[3:]:
        red = "边界" in title
        y += draw_block(x1, y, w1, title, lines, col,
                        bg=(C_RISK_BG if red else C_EDGE_BG),
                        border=(C_RISK if red else C_EDGE)) + GAP

    # ---------------- P2 ----------------
    hx = P2X + PADX
    hw = P2W - PADX * 2
    y = 156
    inner_w2 = (hw - 12) // 2

    def band(y, h, tag):
        s.rect(hx, y, hw, h, fill="#fcfcff", stroke=LINE, rx=8, sw=1, dash="3 3")
        s.text(hx + 8, y + 15, tag, size=9, fill=C_HOST, weight="700")
        return y + 22

    # A
    y = band(y, a_h, "A  接入层 —— 串口线程，绝不阻塞")
    bx = hx + 6
    row1_h = bh(3)
    wsb = 200
    s.rect(bx, y, wsb, row1_h, fill=C_HOST_BG, stroke=C_HOST, rx=6, sw=1)
    s.text(bx + 8, y + 18, "SerialBridge", size=10.4, fill=C_HOST, weight="700")
    for i, t in enumerate(["后台线程 · 拔线自动重连", "reset() 丢掉旧会话帧", "on_event / on_hbt 回调"]):
        s.text(bx + 8, y + 33 + i * LH, t, size=8.6, fill=INK2)
    s.rect(bx + 210, y, 150, row1_h, fill=C_HOST_BG, stroke=C_HOST, rx=6, sw=1)
    s.text(bx + 218, y + 18, "FrameParser", size=10.4, fill=C_HOST, weight="700")
    for i, t in enumerate(["EVT / THB / HBT", "FRM / SNP / BAD", "与 tools 共用一份"]):
        s.text(bx + 218, y + 33 + i * LH, t, size=8.6, fill=INK2)

    rx_x = bx + 370
    rec_h = bh(4)
    s.rect(rx_x, y, hw - 376, row1_h, fill=C_HOST_BG, stroke=C_HOST, rx=6, sw=1)
    s.text(rx_x + 8, y + 18, "Receiver · 按类型分流", size=10.4, fill=C_HOST, weight="700")
    for i, t in enumerate(["EVT → events（seq 去重）", "THB → thumbs/{sid}_{seq}.jpg",
                           "HBT → CameraHub 实时姿态", "BAD → 计数，不逐条打日志"]):
        s.text(rx_x + 8, y + 33 + i * LH, t, size=8.4, fill=INK2)
    y += max(row1_h, rec_h) + 10

    y += draw_block(hx + 6, y, hw - 12, A_CAM[0], A_CAM[1], C_HOST, bg="#e0e7ff") + 10

    # B
    y = band(y, b_h, "B  判定层 —— 规则是下限，大模型只能在此基础上加码")
    # 并排两块：高度一致，手动对齐，不走 draw_block
    y_b = y
    s.rect(hx + 6, y_b, inner_w2, bh(4), fill=C_HOST_BG, stroke=C_HOST, rx=7, sw=1.1)
    s.text(hx + 15, y_b + 18, B_ROW1[0][0], size=10.8, fill=C_HOST, weight="700")
    for i, t in enumerate(B_ROW1[0][1]):
        s.text(hx + 15, y_b + 33 + i * LH, t, size=SIZE, fill=INK2)
    s.rect(hx + 6 + inner_w2 + 12, y_b, inner_w2, bh(4), fill=C_HOST_BG, stroke=C_HOST, rx=7, sw=1.1)
    s.text(hx + 15 + inner_w2 + 12, y_b + 18, B_ROW1[1][0], size=10.8, fill=C_HOST, weight="700")
    for i, t in enumerate(B_ROW1[1][1]):
        s.text(hx + 15 + inner_w2 + 12, y_b + 33 + i * LH, t, size=SIZE, fill=INK2)
    y = y_b + bh(4) + GAP

    y += draw_block(hx + 6, y, hw - 12, B_AGENT[0], B_AGENT[1], C_HOST, bg=C_HOST_BG) + GAP
    y += draw_block(hx + 6, y, hw - 12, B_GATE[0], B_GATE[1], C_RISK) + GAP
    y += draw_block(hx + 6, y, hw - 12, B_EMIT[0], B_EMIT[1], C_HOST, bg=C_HOST_BG) + 10

    # C
    y = band(y, c_h, "C  投递与服务层")
    y_c = y
    for k, (title, lines, col) in enumerate(C_ROW1):
        s.rect(hx + 6 + k * (inner_w2 + 12), y_c, inner_w2, bh(4),
               fill=C_HOST_BG, stroke=C_HOST, rx=7, sw=1.1)
        s.text(hx + 15 + k * (inner_w2 + 12), y_c + 18, title, size=10.8, fill=C_HOST, weight="700")
        for i, t in enumerate(lines):
            s.text(hx + 15 + k * (inner_w2 + 12), y_c + 33 + i * LH, t, size=SIZE, fill=INK2)
    y = y_c + bh(4) + GAP
    y_c = y
    for k, (title, lines, col) in enumerate(C_ROW2):
        s.rect(hx + 6 + k * (inner_w2 + 12), y_c, inner_w2, bh(4),
               fill="#e0e7ff" if k == 0 else C_HOST_BG, stroke=C_HOST, rx=7, sw=1.1)
        s.text(hx + 15 + k * (inner_w2 + 12), y_c + 18, title, size=10.8, fill=C_HOST, weight="700")
        for i, t in enumerate(lines):
            s.text(hx + 15 + k * (inner_w2 + 12), y_c + 33 + i * LH, t, size=SIZE, fill=INK2)
    y = y_c + bh(4) + 10

    # D
    y = band(y, d_h, "D  存储 —— 单一写者，串口线程与 HTTP 共用一个连接")
    s.text(hx + 10, y + 6, "SQLite  data/fallcare.db", size=10, fill=C_STORE, weight="700")
    s.text(hx + 10, y + 24, "events · verdicts · alerts · deliveries · playbooks · reports · sessions", size=8.6, fill=INK2)
    s.text(hx + 10, y + 42, "文件  data/thumbs/*.jpg · 回放帧 · risk_rules.json · contacts.json · playbooks.json", size=8.6, fill=INK2)

    # ---------------- P3 ----------------
    x3 = P3X + PADX
    w3 = P3W - PADX * 2
    y = 156
    for title, lines, col in P3_BLOCKS[:2]:
        y += draw_block(x3, y, w3, title, lines, col, bg=C_APP_BG, lsize=9.2) + GAP

    # 通知出口（自定义）
    warn_lines = [
        ("webhook  ✓ 已实证", C_OK),
        ("127.0.0.1:8899 本地 sink，落盘可查原始报文", INK2),
        ("weixin   ✗ 未通", C_RISK),
        ("ClawBot 返回 messageId，但 token 2026-06 已失效", INK2),
        ("界面只能写「已交网关」，不许写「已发送」", INK2),
        ("SMS      — 未接入", C_WARN),
        ("汇报口径：端→主机→小程序已验证；短信/微信未通", INK2),
    ]
    wh = 34 + len(warn_lines) * LH + 8
    s.rect(x3, y, w3, wh, fill=C_RISK_BG, stroke=C_RISK, rx=7, sw=1.2)
    s.text(x3 + 9, y + 18, "通知出口（真实状态）", size=10.8, fill=C_RISK, weight="700")
    for i, (t, c) in enumerate(warn_lines):
        s.text(x3 + 9, y + 33 + i * LH, t, size=8.8, fill=c,
               weight=("600" if c != INK2 else "normal"))
    y += wh + GAP

    for title, lines, col in P3_BLOCKS[2:]:
        y += draw_block(x3, y, w3, title, lines, col, bg=C_APP_BG, lsize=9.2) + GAP

    # ---------------- 总线 ----------------
    bus_l, bus_r = P1X + P1W, P2X          # 376 .. 436
    s.rect(bus_l + 4, 160, bus_r - bus_l - 8, body_h - 60, fill="#f8fafc", stroke=LINE, rx=6, sw=1)
    cx1, cx2 = bus_l + 18, bus_r - 18
    s.arrow(cx1, TOP + body_h - 60, cx1, 200, stroke=C_EDGE, sw=2.2, marker="arrG")
    s.arrow(cx2, 200, cx2, TOP + body_h - 60, stroke=C_HOST, sw=2.2, marker="arrB")
    s.text((bus_l + bus_r) / 2, 188, "UART4", size=9, fill=MUTED, anchor="middle", weight="700")
    s.text((bus_l + bus_r) / 2, TOP + body_h - 38, "921600 8N1", size=8.6, fill=MUTED, anchor="middle")
    # 不在箭头上贴标签：总线只有 60 px 宽，两个两字标签会压在线上，
    # 方向说明交给底部图例（① 事件上行 / ② 指令下行）。

    # 主机 → 家属端
    s.arrow(P2X + P2W + 4, 300, P3X - 4, 300, stroke=C_APP, sw=2.2)
    s.text((P2X + P2W + P3X) / 2, 292, "HTTP", size=8, fill=C_APP, anchor="middle")
    s.arrow(P3X - 4, 420, P2X + P2W + 4, 420, stroke=MUTED, sw=1.4, dash="4 3")
    s.text((P2X + P2W + P3X) / 2, 412, "GET", size=8, fill=MUTED, anchor="middle")
    s.arrow(P2X + P2W + 4, 620, P3X - 4, 620, stroke=C_RISK, sw=2.2)
    s.text((P2X + P2W + P3X) / 2, 612, "通知", size=8, fill=C_RISK, anchor="middle")

    # ---------------- 图例 ----------------
    LY = BOT + 18
    s.rect(20, LY, 1480, legend_h, fill="#f8fafc", stroke=LINE, rx=10, sw=1)
    s.text(36, LY + 22, "四条数据流（按真实方向，不按「谁调谁」）", size=11, fill=INK, weight="700")

    cols = [
        (36, C_EDGE, "① 事件上行", ["板子只在事件期间推帧：EVT（判断）+ THB（图）", "+ HBT（心跳，30 帧一条）"]),
        (404, C_HOST, "② 指令下行", ["LIVE1/LIVE0 开关推流、RST 复位；带 ACK 回执，", "与事件共用同一条 UART"]),
        (772, C_APP, "③ 家属取数", ["小程序每 20 s 拉 /api/alerts（不是推送）；", "Web 走 WebSocket + MJPEG"]),
        (1140, C_RISK, "④ 通知外发", ["dispatch → notify：webhook 已实证（本地 sink），", "微信仅网关受理、无送达回执"]),
    ]
    for lx, col, title, desc in cols:
        s.text(lx, LY + 52, title, size=10, fill=col, weight="700")
        for i, d in enumerate(desc):
            s.text(lx, LY + 70 + i * 15, d, size=8.6, fill=INK2)

    s.text(36, LY + 118, "协议一览：UART 921600 8N1（EVT/THB/HBT 行协议 + 二进制图体） · HTTP/REST + WebSocket（浏览器侧） · "
                         "MJPEG multipart（视频） · OpenAI 兼容 HTTPS（DeepSeek 视觉复核） · SQLite（落库）", size=9, fill=MUTED)
    s.text(36, LY + 136, "生成时间 2026-11-17 · 依据本仓库实际代码（行号见「02-代码地图」）· 图中数值均为实测，未实测项已标注", size=8.6, fill=MUTED)

    s.save("01-技术架构图.svg", "FallCare 技术架构图")


# ===========================================================================
# 图 2 · 代码地图（文件 → 行号区块 → 职责）
# ===========================================================================
def fig_code_map():
    # (文件名, 总行数, 颜色, [(起, 止, 区块名, 职责)])
    LEFT = [
        ("edge-k230d/ai_mix.py", 1316, C_EDGE, [
            (1, 57, "文件头 / 依赖 / 模型分工说明", "为什么四模型、实测耗时"),
            (58, 233, "配置区（全部阈值）", "FALL_SCORE .35 · TRUNK_VETO 45 · HOLD 3s · LATCH 60s"),
            (238, 296, "db_load / db_search", "人脸库 .bin 特征加载与比对"),
            (297, 320, "write_all / pad_param", "UART 整包写完 · 模型输入 padding"),
            (321, 396, "trunk_deg / geom_diag / body_metrics", "躯干角、框高宽比、头髋关系 —— 判定的物理量都在这里"),
            (397, 493, "draw_pose / draw_faces / draw_fall / draw_state_text", "板载屏与 JPEG 上的叠层"),
            (494, 600, "main() 初始化", "UART4 → Sensor 双通道 → Display → 四模型加载"),
            (601, 874, "main() 帧循环前半", "读图 → 三模型推理 → 人脸识别 → 绘制"),
            (875, 1105, "main() 状态机", "lie_ok / lie_credible / 锁存 / 降级"),
            (1106, 1180, "main() 事件组装与发送", "need_send 判据 → EVT json + bbox"),
            (1181, 1277, "main() 推流与收尾", "FRM/SNP 编码、LIVE 开关、Display.deinit"),
            (1278, 1316, "_run() 启动入口", "异常兜底 + 整板重入"),
        ]),
        ("edge-k230d/uart_tx.py", 239, C_EDGE, [
            (1, 62, "文件头 / 行协议说明", "EVT/THB/HBT/FRM/SNP/ACK 的格式与 seq 语义"),
            (63, 84, "_now_ts / _dumps", "时间戳与 JSON（板子上没有 json 模块也能跑）"),
            (85, 141, "class UartTx · 初始化与底层写", "_write 整包写完；_spool 图体分片暂存"),
            (142, 186, "send_event / send_heartbeat", "EVT + THB 封包 · HBT 心跳"),
            (187, 231, "feed_rx / tick", "收 ACK；tick 重传未确认事件"),
        ]),
        ("edge-k230d/fall_fusion.py", 444, C_EDGE, [
            (1, 102, "文件头 / 常量", "早期融合判决：用关键点几何判，不靠模型分"),
            (103, 165, "trunk_geometry / leg_extension / head_below_hip", "躯干角、腿伸展、头低于髋 —— 三个物理判据"),
            (166, 288, "class FallJudge", "帧窗计数 + 冷却；feed() 出 stage"),
            (289, 444, "make_seq / evaluate / demo_trace", "合成序列回归，不用上板就能验"),
        ]),
        ("edge-k230d/face_reg.py", 297, C_EDGE, [
            (1, 72, "文件头 / 配置", "为什么每人存 5 张而不是平均成一个点"),
            (73, 88, "draw_ui", "采集取景框与张数计数"),
            (89, 269, "main()", "实时采集 → 提特征 → 落盘 name__i.bin"),
            (270, 297, "_run()", "启动入口"),
        ]),
        ("server/serial_bridge.py", 324, C_HOST, [
            (48, 63, "_load_frame_parser()", "按路径加载 tools/serial_log.py，解析逻辑只有一份"),
            (64, 166, "class Receiver", "EVT→events（seq 去重）/ THB→jpg / HBT→姿态 / BAD→计数"),
            (167, 324, "class SerialBridge", "后台线程、拔线自动重连、reset 丢旧会话帧"),
        ]),
        ("server/camera.py", 589, C_HOST, [
            (46, 180, "CameraHub.__init__ / set_live", "环形缓冲 200 帧、按需推流、viewer 计数"),
            (181, 227, "feed_frame / feed_snap", "FRM 只留最新帧；SNP 落盘抓拍"),
            (228, 303, "set_ai_state / _posture_locked", "HBT st 转实时姿态；onset 与 ONSET_HOLD 120s"),
            (304, 401, "latest / grab / wait_new", "取最新帧、主动抓拍（等新帧）、长轮询"),
            (402, 486, "window / capture_event", "按 stage 分档钉帧（3s / 6s），开线程不阻塞串口"),
            (487, 553, "fps / status / reset", "帧率、健康状态、重连清场"),
            (555, 589, "multipart_stream()", "MJPEG boundary 推流生成器"),
        ]),
        ("server/risk.py", 309, C_EDGE, [
            (55, 73, "rules_path / load_rules", "规则表按 mtime 热加载"),
            (74, 99, "_hour_of / is_night / _match_stage", "夜间判定（用 received_at，不是端侧相对 ts）"),
            (100, 163, "_match()", "逐字段匹配：type/stage/score/temporal/night/age/verdict"),
            (164, 204, "classify()", "先到先得，首个命中即返回；永不抛异常"),
            (243, 271, "selftest()", "规则表自检（CASES）"),
        ]),
        ("server/review.py", 318, C_APP, [
            (70, 105, "_client / _parse", "OpenAI 兼容客户端；解析 verdict/confidence"),
            (106, 153, "review_thumb()", "单图复核（老路径）"),
            (154, 257, "pick_frames / review_frames", "最多 5 帧，按时间排序喂给模型"),
            (258, 318, "load_event_frames / review_text_only", "从磁盘读帧；纯文本兜底"),
        ]),
        ("server/agent.py", 696, C_RISK, [
            (53, 86, "常量 / SYSTEM_PROMPT", "LEVEL_NAME · FAST_L2_SCORE .55 · 值班长人设"),
            (90, 152, "load_profile / _auto_review", "住户档案；needs_review 时先看图"),
            (188, 283, "_build_tools()", "五个工具：read_event/read_history/read_profile/inspect_image/finalize"),
            (287, 342, "_dispatch_async / _in_quiet_hours / _parse_merged", "投递不回流异常；静默时段；合并列表解析"),
            (343, 462, "_emit_alert()", "同类合并（只升不降）· 静默 · 误报抑制 · L0 占位"),
            (466, 665, "triage_event()", "规则 → 复核 → fast-path → agent → 四道裁决闸 → 落库"),
            (666, 696, "main()", "命令行单事件调试入口"),
        ]),
    ]

    RIGHT = [
        ("server/dispatch.py", 359, C_HOST, [
            (62, 122, "ensure_playbooks / load_members / load_profile", "预案入库、联系人、住户档案"),
            (126, 174, "render()", "通知正文：住户/时间/判定/建议/回放链接"),
            (178, 262, "_send_one / dispatch", "层级→成员→通道；写 deliveries；sent/submitted 区分"),
            (263, 330, "escalate / sweep / _next_tier", "超时未确认升层；到顶写「已到最高层级」"),
            (330, 359, "start_watcher()", "每 5 s 巡视一次"),
        ]),
        ("server/notify.py", 296, C_APP, [
            (55, 65, "_log_line", "notify.log 落盘"),
            (66, 121, "send_webhook / send_console", "回环用 trust_env=False；校验 errcode"),
            (122, 254, "openclaw_cmd / send_weixin", "调 openclaw CLI，只认 messageId → 无回执"),
            (267, 296, "success_status / send", "RECEIPT_UNCONFIRMED={weixin} → submitted"),
        ]),
        ("server/db.py", 666, C_STORE, [
            (29, 158, "SCHEMA", "七张表：events / verdicts / alerts / deliveries / playbooks …"),
            (164, 226, "open_db / _migrate", "补列迁徙（WAL、索引）"),
            (253, 364, "insert_event / attach_* / query_events", "seq 去重、缩略图与多帧回写"),
            (368, 460, "add_verdict / add_alert / recent_alerts", "复核记录、告警落库、L0 过滤"),
            (464, 592, "playbook / delivery / ack 相关", "层级投递、ack、误报、超时查询"),
            (596, 666, "stats / save_report / get_report", "统计与日报存取"),
        ]),
        ("server/api.py", 819, C_HOST, [
            (84, 119, "class Hub", "发布订阅：收包线程 → 事件循环 → 所有 WS"),
            (122, 248, "lifespan()", "建 CameraHub → 起 SerialBridge → 装预案/巡视 → 挂日报定时"),
            (180, 210, "_on_event_publish / _on_event_frames", "WS 推送 + 开线程钉帧 + 回写帧名单"),
            (285, 366, "健康 / 配置 / 统计 / 日报 / 会话", "GET /api/health|config|stats|reports|sessions"),
            (371, 428, "事件查询与静态资源", "GET /api/events、/{id}、/frame/{idx}、/thumb"),
            (439, 560, "相机接口", "status / latest.jpg / live / stream(MJPEG) / grab"),
            (579, 663, "复核与注入", "POST /review、/inject（演示与压测）"),
            (667, 754, "告警接口", "GET alerts、ack、false-alarm、deliveries、dispatch"),
            (755, 819, "WS /ws 与静态页", "实时推送；web/ 静态挂载"),
        ]),
        ("server/report.py", 550, C_APP, [
            (78, 100, "day_range / month_range", "自然日 / 自然月边界"),
            (101, 193, "compute_metrics()", "事件、告警、响应、投递、复核五组指标"),
            (232, 361, "verify_summary / template_summary / write_summary", "摘要数字必须能在指标里找到"),
            (370, 448, "generate / db_save / schedule_daily", "生成、落库、每天 08:00 定时"),
        ]),
        ("server/config.py", 277, C_STORE, [
            (34, 145, "load_dotenv / Settings / load", "全部配置项与环境变量覆盖"),
            (181, 265, "check / dump / main", "配置自检与打印"),
        ]),
        ("miniprogram/（3 页 + 1 工具）", 996, C_APP, [
            (1, 64, "app.js", "globalData.baseUrl = http://192.168.86.2:8787"),
            (1, 87, "utils/api.js", "wx.request 封装 · levelMeta · fmtTime"),
            (1, 365, "pages/alerts/alerts.js", "列表 + setInterval 20 s 轮询 + 实时姿态"),
            (1, 353, "pages/detail/detail.js", "详情 + 13 张叠层回放 + 投递状态灰标"),
            (1, 127, "pages/report/report.js", "日报卡片"),
        ]),
        ("web/（4 页）", 1447, C_APP, [
            (1, 506, "index.html", "看板主界面：WS 实时事件 / 告警 / 统计"),
            (1, 305, "live.html", "实时画面（MJPEG <img> 长连接）"),
            (1, 394, "replay.html", "事件回放（投屏 / 逐帧）"),
            (1, 242, "preview.html", "抓拍预览与联调"),
        ]),
        ("tools/（39 个脚本）", 0, C_STORE, [
            (1, 490, "board_deploy.py", "部署：写文件 → 软复位 → 等 USB 枚举 → 起跑"),
            (1, 134, "watch_and_triage.py", "守护进程：pending 优先级插队 + 调 agent"),
            (1, 165, "check_merge.py", "内存库验合并 5 场景（不碰生产库）"),
            (1, 237, "posture_watch.py", "2Hz 采样姿态，抓「躺着但 st 掉 0」"),
            (1, 124, "webhook_sink.py", "本地投递存证（8899，落盘可查）"),
            (1, 500, "serial_log.py", "FrameParser 权威实现，服务端直接复用"),
            (1, 312, "fusion_eval.py", "离线跑合成序列，评估分级阈值"),
        ]),
    ]

    # 先算高度
    def panel_h(rows):
        return 32 + len(rows) * 23 + 10

    left_h = 110 + sum(panel_h(r[3]) + 12 for r in LEFT)
    right_h = 110 + sum(panel_h(r[3]) + 12 for r in RIGHT)
    H = max(left_h, right_h) + 112

    s = SVG(1520, H)
    s.text(28, 48, "FallCare 代码地图 · 功能 → 文件 → 行号区块", size=25, weight="700")
    s.text(28, 76, "行号为本仓库当前实际值（wc -l 与 grep 核对过）。改代码后行号会漂，以函数名为准、行号为辅。",
           size=12, fill=MUTED)

    def draw_column(items, x0, y0, w):
        y = y0
        for fname, total, col, rows in items:
            ph = panel_h(rows)
            s.rect(x0, y, w, ph, fill="#ffffff", stroke=col, rx=9, sw=1.2)
            s.rect(x0, y, w, 28, fill=col, stroke=col, rx=9, sw=0)
            s.rect(x0, y + 18, w, 10, fill=col, stroke=col, rx=0, sw=0)
            s.text(x0 + 10, y + 19, fname, size=11.5, fill="#ffffff", weight="700")
            if total:
                s.text(x0 + w - 10, y + 19, "%d 行" % total, size=9.5, fill="#ffffff", anchor="end")

            ry = y + 34
            for (a, b, name, desc) in rows:
                if b > a:
                    s.text(x0 + 10, ry + 14, "L%d–%d" % (a, b), size=8.9, fill=col,
                           weight="600", family=MONO)
                else:
                    s.text(x0 + 10, ry + 14, "—", size=8.9, fill=MUTED, family=MONO)
                s.text(x0 + 84, ry + 14, name, size=9.4, fill=INK, weight="600")
                s.text(x0 + 400, ry + 14, desc, size=8.5, fill=MUTED)
                ry += 23
            y += ph + 12
        return y

    left_end = draw_column(LEFT, 24, 104, 726)
    right_end = draw_column(RIGHT, 772, 104, 724)

    # 底部说明
    by = max(left_end, right_end) + 8
    s.rect(24, by, 1472, H - by - 24, fill="#f8fafc", stroke=LINE, rx=9, sw=1)
    s.text(40, by + 22, "怎么用这张图", size=11, fill=INK, weight="700")
    s.text(40, by + 40, "找「某个功能在哪」：端侧判定 ai_mix.py L875–1105 · 端侧行协议 uart_tx.py L85–231 · 串口接入 serial_bridge.py L64–324 · "
                        "环形缓冲 camera.py L46–180 · 规则 risk.py L100–204 · Agent 裁定 agent.py L466–665 · 投递 dispatch.py L178–330 · 接口 api.py", size=9.2, fill=INK2)
    s.text(40, by + 56, "找「某个数从哪来」：trunk_deg 在 ai_mix.py L321 · 阈值全在 L58–233 · 规则表 data/risk_rules.json（按 mtime 热加载）· "
                        "裁决闸在 agent.py L560–650 · 实收报文看 data/webhook_sink.log · 每次判定落 verdicts 表", size=9.2, fill=INK2)
    s.text(40, by + 72, "注意：ai_mix.py 的 main() 是 780 行巨型函数，行号只是导航，真正的边界是注释块和变量名（fall_latched / lie_ok / lie_credible / need_send）；"
                        "改完必须重启后端与守护进程，代码不热加载。", size=9.2, fill=C_RISK)

    s.save("02-代码地图.svg", "FallCare 代码地图")


# ===========================================================================
# 图 3 · 全流程时序（15 步，左侧数据 / 中间动作 / 右侧方法协议与代码）
# ===========================================================================
def fig_flow():
    steps = [
        ("采集", "Sensor 双通道出图",
         "chn0 640×480 RGB565\nchn1 640×360 RGBP888",
         "ISP 硬件分路；两种格式互斥\nai_mix.py L494–600", C_EDGE),
        ("推理", "四模型串行前向",
         "pose 17 关键点 / falldown 框+分数\nface_det 框+五官 / face_rec 512 维",
         "KPU + MMZ 常驻；单帧 144 ms\nai_mix.py L601–700", C_EDGE),
        ("端侧判定", "状态机给出 stage",
         "stage ∈ normal / suspected / confirmed / uncertain\n证据：trunk_deg · body_wh · lie_credible",
         "lie_ok + 锁存 + 躯干角；半身不判\nai_mix.py L875–1105", C_EDGE),
        ("编码上行", "组帧发串口",
         "EVT {seq,type,stage,score,who,ev{...},bbox}\nTHB 缩略图 JPEG（紧跟 EVT）",
         "行协议 + 二进制体；seq 递增\nai_mix.py L1106–1180", C_EDGE),
        ("传输", "UART4 921600",
         "字节流：EVT / THB / HBT / FRM / SNP\nHBT 每 30 帧一条（st/trunk/fps）",
         "921600 8N1，无硬件流控\nUART 占单帧 66%（150–160 ms）", C_STORE),
        ("分帧", "FrameParser 切帧",
         "kind + payload（dict / (seq, bytes)）",
         "按行头切分，坏帧计 BAD\nserial_bridge.py L48–63", C_HOST),
        ("入库分流", "Receiver 按类型落库",
         "events 行（seq 唯一，重传去重）\nthumbs/{sid}_{seq}.jpg；HBT → 实时姿态",
         "SQLite 单写者；去重靠 seq\nserial_bridge.py L64–166", C_HOST),
        ("帧汇聚", "环形缓冲 + 钉帧",
         "200 帧 ≈ 40 s ≈ 1.5 MB\n事件后钉 3 s / 6 s 窗口",
         "内存 deque；开线程写盘不阻塞串口\ncamera.py L402–486", C_HOST),
        ("规则定级", "risk.classify",
         "输入：events 行 + 档案 + 复核\n输出：level / rule_id / why / playbook",
         "JSON 规则表先到先得；L2 需 confirmed\nrisk.py L100–204", C_RISK),
        ("视觉复核", "多帧送审（可选）",
         "5 张 JPEG + 相对时间 + 事件上下文\n返回 verdict / confidence / trajectory",
         "HTTPS OpenAI 兼容 → DeepSeek\nreview.py L154–257", C_RISK),
        ("Agent 裁定", "LangChain create_agent",
         "工具调用轨迹 + finalize(level, action, reason)",
         "5 工具；recursion_limit=16\nagent.py L188–283 / L527–565", C_RISK),
        ("裁决闸", "四道门收口",
         "level 0/1/2 + temporal_hold 等标记",
         "规则下限 / 时序 hold / suspected 封顶 / uncertain 封顶\nagent.py L560–650", C_RISK),
        ("告警落库", "_emit_alert",
         "alerts 行（level, channel, rule_id, rule_why, merged_events）",
         "同类合并只升不降；L0 也落库占位\nagent.py L343–462", C_RISK),
        ("投递", "dispatch → notify",
         "deliveries 行 + 正文（住户/时间/判定）\nwebhook POST JSON / weixin CLI",
         "HTTP(S)；回环 trust_env=False\n状态 sent / submitted / failed", C_APP),
        ("家属处置", "小程序/Web 查看与确认",
         "GET /api/alerts（20 s 轮询）\nPOST /ack · /false-alarm",
         "REST + WS + MJPEG；未确认超时升层\ndispatch.py L263–330", C_APP),
    ]

    row_h = 74
    top = 112
    H = top + len(steps) * row_h + 132

    s = SVG(1520, H)
    s.text(28, 48, "FallCare 全流程时序 · 一次跌倒从像素到家属手机", size=25, weight="700")
    s.text(28, 76, "左列＝实际传输的数据；中列＝动作；右列＝方法与代码位置。虚线为「可选/异步」，实线为主链路。",
           size=12, fill=MUTED)

    # 表头
    s.text(40, top - 8, "传输的数据", size=10, fill=MUTED, weight="700")
    s.text(600, top - 8, "动作", size=10, fill=MUTED, weight="700")
    s.text(880, top - 8, "方法与代码位置", size=10, fill=MUTED, weight="700")

    for i, (title, action, data, method, col) in enumerate(steps):
        y = top + i * row_h
        # 左：数据
        s.rect(24, y, 336, row_h - 12, fill="#f8fafc", stroke=LINE, rx=6, sw=1)
        s.text(34, y + 18, data, size=8.6, fill=INK2, lh=13)

        # 中：动作
        s.rect(372, y, 480, row_h - 12, fill="#ffffff", stroke=col, rx=6, sw=1.3)
        s.badge(384, y + 8, "%02d" % (i + 1), col, width=30)
        s.text(422, y + 22, title, size=12.5, fill=col, weight="700")
        s.text(422, y + 40, action, size=9.5, fill=INK2)

        # 右：方法
        s.rect(860, y, 636, row_h - 12, fill="#fcfcff", stroke=LINE, rx=6, sw=1)
        s.text(870, y + 18, method, size=8.8, fill=INK2, lh=13)

        # 连接箭头
        s.arrow(362, y + (row_h - 12) / 2, 371, y + (row_h - 12) / 2, stroke=col, sw=1.8)
        s.arrow(852, y + (row_h - 12) / 2, 858, y + (row_h - 12) / 2, stroke=LINE, sw=1.2)

    # 底部口径
    by = top + len(steps) * row_h + 6
    s.rect(24, by, 1472, 108, fill="#fef2f2", stroke=C_RISK, rx=9, sw=1)
    s.text(40, by + 22, "读这张图要记住的三件事", size=11, fill=C_RISK, weight="700")
    s.text(40, by + 44, "① 端侧只在「全身入画 + 框高 ≥ 80 px」时出判定；半身、太远时它整段跳过，既不报也不说 —— 这是最隐蔽的漏报形态。",
           size=9.4, fill=INK2)
    s.text(40, by + 64, "② L2 必须建立在端侧 confirmed 之上。suspected / uncertain 最多 L1：主机大模型不许替板子确认它没确认的事。",
           size=9.4, fill=INK2)
    s.text(40, by + 84, "③ 「发出去」不等于「送达」。weixin 只有 messageId 没有回执，状态只能记 submitted；唯一可实证的出口是本地 webhook sink。",
           size=9.4, fill=INK2)

    s.save("03-全流程时序.svg", "FallCare 全流程时序")


if __name__ == "__main__":
    fig_architecture()
    fig_code_map()
    fig_flow()
