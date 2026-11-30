def fig_architecture():
    """技术架构图。

    布局原则：所有方块高度由「行数 × 行距」算出来，不写死。
    第一版写死高度，最后一行全贴在框底被切掉——这种图发给别人是要被笑的。
    面板高度取三列最大值，保证底边齐平。
    """
    SIZE, LH, GAP = 9.8, 15.2, 10
    PADX = 16

    def bh(n, tpad=34):
        """块高：标题 18 + n 行正文 + 底部留白。"""
        return tpad + n * LH + 6

    # ---------------- ① 端侧 ----------------
    P1_BLOCKS = [
        ("Sensor 双通道 ISP（两种格式互斥）", [
            "chn0  640×480 RGB565 → JPEG / 上屏",
            "chn1  640×360 RGBP888 → KPU 输入，必须 360",
            "板载 ISP 参数全不可调，画质只能靠环境光",
        ], C_EDGE),
        ("KPU 模型（常驻 MMZ，不占 Python 堆）", [
            "pose · 3.6 MB · 42 ms · 17 关键点",
            "falldown · pad140 · 43 ms · 跌倒框 + 分数",
            "face_det · 571 KB · 10 ms · 人脸框与五官",
            "face_rec · 46 MB · 39 ms · 512 维（库空不加载）",
        ], C_EDGE),
        ("端侧判定状态机（只在全身入画时成立）", [
            "NORMAL(0) → SUSPECTED(1) → CONFIRMED(2)",
            "判据 lie_ok + lie_credible + trunk_deg ≥ 45°",
            "fall_latched 锁存：人没站起来就不降级（≤60 s）",
            "不满足 → uncertain 上报（crd=0，后端只当线索）",
            "重复上报去重 CONF_DUP 5 s / QUIET_RESET 5 s",
            "半身或太远 → 整段跳过，静默（最隐蔽的漏报）",
        ], C_EDGE),
        ("关键阈值（ai_mix.py L58–233）", [
            "FALL_SCORE 0.35 · TRUNK_VETO 45° · LIE_CONFIRM 5 s",
            "HOLD_MS 3 s · LATCH_MAX 60 s · UP_RELEASE 连续帧",
            "HBT 每 30 帧一条 ≈ 6.8 s（4.4 fps）",
        ], C_EDGE),
        ("上行编码（事件驱动，正常态不发帧）", [
            "EVT <json> · 事件帧：类型/阶段/分数/证据",
            "THB <seq> <len> + 二进制 · 缩略图，紧跟 EVT",
            "HBT <json> · 心跳：st / trunk / fps / mem",
            "FRM / SNP · 预览帧 / 抓拍帧（不进 events 表）",
        ], C_EDGE),
        ("下行指令解析（同一条 UART）", [
            "LIVE1 / LIVE0 · 开/关推流 → ACK LIVE 1|0",
            "RST · 整板复位；ACK · 重传确认",
            "状态跃迁当帧补发 HBT，不等周期",
        ], C_EDGE),
        ("板载屏 ST7701 640×480（背光 GPIO5）", [
            "本地叠加 NORMAL / FALL / p=0.86（英文，无字库）",
        ], C_EDGE),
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
        ("risk.classify() · 规则表先行", [
            "12 条规则，先到先得，首个命中即返回",
            "L2 规则一律要求 stage=confirmed",
            "temporal 判据 = trunk_deg ≥ 45（不是 fell_from_upright）",
            "JSON 规则表按 mtime 热加载，改完不用重启",
        ], C_HOST),
        ("review · 视觉复核（多帧，不是单张）", [
            "MAX_FRAMES=5，detail=low，单图封顶 1024",
            "返回 verdict / confidence / trajectory",
            "5 帧 1410 tokens / 2.7 s < 单图 450 tokens / 3.8 s",
            "OpenAI 兼容协议 → DeepSeek",
        ], C_HOST),
    ]
    B_AGENT = ("agent · LangChain create_agent + DeepSeek", [
        "工具：read_event · read_history · read_profile · inspect_image · finalize",
        "提示词把职责定成「裁定」而非「看图」；finalize 必须且只能调一次",
        "fast-path：confirmed 且 score ≥ 0.55 → 不问模型，秒级 L2",
        "recursion_limit=16；模型挂掉 → rule-fallback，永远有输出",
    ], C_HOST)
    B_GATE = ("裁决闸 · 四道门，防「越权」与「凭空降级」", [
        "① 规则是下限：模型想压级，除非它给出 not_fall 的视觉证据",
        "② 时序 hold：端侧实测 trunk ≥ 45° → 单帧 not_fall 不许压级（躺沙发 trunk=-1 才放行）",
        "③ suspected 封顶 L1：端侧自己都没确认，主机不许替它发 L2",
        "④ uncertain 封顶 L1：端侧说看不清，不许凭模糊画面拍板",
        "另：uncertain 且无截图 → 直接不问模型（问了就是让它猜）",
    ], C_RISK)
    B_EMIT = ("_emit_alert() · 落库前最后一道整形", [
        "同类合并：同 track 窗口内只留一条，级别只升不降；排除 L0 占位（否则真告警被吸收且不推送）",
        "静默时段 / 误报抑制 / L0 也落 alerts（level=0, channel=none，避免守护进程重复处置）",
    ], C_HOST)

    # ---------------- ② 主机：C 投递与服务 ----------------
    C_ROW1 = [
        ("dispatch · 预案与升级", [
            "playbook → 收件层级 child / doctor / community",
            "每条投递带 deadline，超时 sweep 每 5 s 升层",
            "文案：住户 / 时间 / 判定 / 建议 / 回放链接",
            "到顶仍无人确认 → 记「已到最高层级」",
        ], C_HOST),
        ("notify · 四通道适配器", [
            "webhook → POST JSON（企微/钉钉/飞书通用结构）",
            "weixin → openclaw CLI（只有 messageId，无回执）",
            "console / mock；回环 trust_env=False 绕代理",
            "RECEIPT_UNCONFIRMED → 成功记 submitted",
        ], C_HOST),
    ]
    C_ROW2 = [
        ("FastAPI 对外接口", [
            "REST 22 个端点（事件/告警/相机/日报）",
            "WebSocket /ws · 实时事件与统计推送",
            "MJPEG /api/camera/stream · 长连接",
            "Hub 发布订阅：慢客户端丢旧帧，绝不阻塞",
        ], C_HOST),
        ("report · 日报", [
            "每天 08:00 生成前一天（月度同构）",
            "指标：事件 / 告警 / 响应 / 投递 / 复核",
            "verify_summary：摘要里的数字必须能在指标里找到",
            "sent + submitted 合并计「通知发出」",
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
    ]

    # ---------------- 先算高度 ----------------
    p1_h = sum(bh(len(b[1])) for b in P1_BLOCKS) + len(P1_BLOCKS) * GAP + 158
    a_h = 22 + bh(3) + GAP + bh(4) + 10
    b_h = 22 + bh(4) + GAP + bh(4) + GAP + bh(5) + GAP + bh(2) + 10
    c_h = 22 + bh(4) + GAP + bh(4) + 10
    d_h = 22 + 2 * 16 + 10
    p2_h = a_h + b_h + c_h + d_h + 30
    p3_h = sum(bh(len(b[1])) for b in P3_BLOCKS) + len(P3_BLOCKS) * GAP + 14

    body_h = max(p1_h, p2_h, p3_h, 1010)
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
    bar_h = 34 + len(bars) * 16 + 34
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
        y += draw_block(x1, y, w1, title, lines, col, bg=C_EDGE_BG) + GAP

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
    s.text(hx + 10, y + 10, "SQLite  data/fallcare.db", size=10, fill=C_STORE, weight="700")
    s.text(hx + 10, y + 26, "events · verdicts · alerts · deliveries · playbooks · reports · sessions", size=8.6, fill=INK2)
    s.text(hx + 10, y + 46, "文件  data/thumbs/*.jpg · risk_rules.json · contacts.json · playbooks.json", size=8.6, fill=INK2)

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
    s.text(cx1 - 6, 210, "事件", size=8, fill=C_EDGE, anchor="middle")
    s.text(cx2 + 6, 210, "指令", size=8, fill=C_HOST, anchor="middle")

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
