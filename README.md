# FallCare — 端云协同家庭看护系统

面向独居老人的跌倒监测与家属通知系统。摄像头不上云，端侧本地推理，主机侧只做省钱省谎的复核，最终由家属自己决定要不要动手。

> **设计轴心**：误报的代价是家属烦一次，漏报的代价是老人没命——两者不对等。
> 所以端侧负责「不漏」，主机负责「不误」，家属负责「决定」。

---

## 为什么这么切

跌倒检测的常见做法是「一个模型 + 一个阈值」。真做起来会撞上三道墙：

| 墙 | 具体表现 | FallCare 的应对 |
|---|---|---|
| 端侧算力墙 | K230D 只有 6 TOPS，跑不动大模型 | 四个小模型按帧间隔错峰常驻，实测 5.0 fps |
| 语义墙 | falldown 只输出检测框，「躺沙发」和「躺地板」框一样扁 | 主机侧多帧视觉复核，判断场景语义 |
| 代价墙 | 把阈值调高→漏报，调低→天天误报 | 分级响应：实测横躺直达 L2，疑似才走复核 |

---

## 架构

```mermaid
flowchart LR
    subgraph 端侧["端侧 K230D（CanMV MicroPython）"]
        A1[摄像头 640×360] --> A2[pose 320×320<br/>每帧 42ms]
        A1 --> A3[falldown 640×640<br/>每 2 帧 43ms]
        A1 --> A4[face_det 320<br/>每 3 帧 10ms]
        A1 --> A5[face_rec 112×112<br/>每 15 帧 40ms]
        A2 & A3 --> A6[状态机<br/>三判据 + 躯干角 + 锁存]
        A6 -->|EVT 行协议| A7[UART4<br/>921600 8N1]
    end

    subgraph 主机["主机中台（FastAPI + SQLite）"]
        B1[serial_bridge<br/>FrameParser] --> B2[(events)]
        B2 --> B3[risk.classify<br/>12 条规则先到先得]
        B3 --> B4{需要复核?}
        B4 -->|有图| B5[review<br/>多帧视觉复核]
        B5 --> B3
        B4 --> B6[LangChain Agent<br/>场景裁定 / 跨事件窗口]
        B6 --> B7[裁决闸<br/>规则是下限]
        B7 --> B8[(alerts)]
        B8 --> B9[dispatch<br/>升级链]
    end

    subgraph 家属["家属端"]
        C1[微信小程序<br/>20s 轮询]
        C2[Web 回放页<br/>13 帧叠层]
        C3[微信 / 短信]
    end

    A7 -->|USB 串口 COM4| B1
    B9 --> C1 & C2 & C3
```

**关键约束**：端侧判定只在「全身入画 + 框高 ≥ 80px」时成立。半身凑近时它不判，不是判不准——这个边界写在 `edge-k230d/ai_mix.py:MIN_BOX_H`，也写在 `docs/FallCare-技术文档.md`。

---

## 端云职责边界

| 角色 | 职责 | 绝对不能做 |
|---|---|---|
| 端侧 K230D | 出判据：`stage` / `score` / `trunk_deg` / `track` | 不做场景语义判断 |
| 规则表 `server/risk.py` | 定级：给定事实 → `level` + `rule_id` | 看不见单条事件之外的东西 |
| LLM Agent `server/agent.py` | 观察：场景语义、跨事件窗口 | 不定级；每条事实主张必须过 SQL 复核 |
| 裁决闸 | 兜底：规则是下限、疑似封顶 L1 | 不推翻端侧实测横躺 |

分级定义：`L0` 静默留痕 / `L1` 站内提醒 / `L2` 立即通知家属。

---

## 目录

```
family-guardian/
├── edge-k230d/          端侧 CanMV MicroPython
│   ├── ai_mix.py        ★ 主程序 1316 行：四模型 + 状态机 + 串口 + 推流
│   ├── fall_fusion.py   融合判据实验
│   ├── cam_stream.py    视频流上行
│   └── probe_*.py       板端探针（画质 / FPS / 人脸 / 模型基准）
├── server/              主机中台 5207 行
│   ├── api.py           819 行 / 28 个接口
│   ├── agent.py         696 行：LangChain Agent + 五工具 + 裁决闸
│   ├── db.py            666 行：7 张表 + 迁移
│   ├── camera.py        589 行：环形缓冲 + 事件钉帧
│   ├── report.py        550 行：日报 / 周报
│   ├── dispatch.py      359 行：联系人升级链
│   ├── serial_bridge.py 327 行：串口 → 事件 → 落库
│   ├── review.py        318 行：多帧视觉复核
│   ├── risk.py          309 行：12 条规则漏斗
│   └── notify.py        296 行：微信 / 短信 / Webhook
├── tools/               30 个运维与验证脚本
├── miniprogram/         家属端微信小程序
├── web/                 回放页（投屏用）
├── docs/
│   ├── FallCare-技术文档.md          14 章 56 节
│   ├── board-recovery.md             板子恢复手册
│   └── diagrams/                     架构图 / 代码地图 / 时序图
├── data/
│   ├── risk_rules.json   ★ 12 条规则（先到先得）
│   ├── playbooks.json    处置剧本
│   ├── profile.example.json
│   └── fusion_eval_80.csv   80 条融合评测集
├── 启动全链路.bat        一键起三进程（后端 / 守护 / sink）
└── 启动中台.bat
```

---

## 快速开始

### 主机中台（无板子也能跑回放）

```bash
# 1. 依赖（Python 3.12）
pip install -r requirements.txt

# 2. 配置
cp .env.example .env
# 填入 DEEPSEEK_API_KEY；串口按实际改 FALLCARE_PORT

# 3. 起服务（注意：不要加 --no-serial，那是纯回放模式）
python -m server.api --host 0.0.0.0

# 4. 另开一个窗口起告警守护（不跑这个就不会有告警）
python -u tools/watch_and_triage.py

# 5. 验证
curl http://127.0.0.1:8787/api/camera/status
```

Windows 上双击 `启动全链路.bat` 等价于上面 3、4 两步加一个本地 webhook sink，三个窗口独立，关窗即停。

### 端侧 K230D

```bash
# 部署（等 REPL 提示符 → 写文件 → 复位 → 等 USB 重新枚举 → 起跑）
python -u tools/board_deploy.py

# 等板子重新出现（别用轮询 open，PermissionError 13 会卡死驱动）
python -u tools/port_watch.py
```

板子侧的硬约束（踩过的坑，都在 `docs/board-recovery.md`）：每轮开跑前必须整板复位；`Display.show_image()` 必须在 `sensor.run()` 之后，否则永久阻塞只能物理 RESET；双通道格式互斥，chn1 必须 640×360。

---

## 实测基线

以下数字全部来自真机实测，不是估算：

| 指标 | 实测值 | 条件 |
|---|---|---|
| 端侧整机帧率 | **5.0 fps** | 四模型 + 屏 + 推流，堆 3.87~3.89 MB 不降 |
| 单帧耗时 | pose 42ms / falldown 43ms / face 10ms / JPEG 36ms | 320×320 / 640×640 / 320 / 640×360 |
| 串口耗时 | **150~160 ms / 条**（占单帧 66%，真瓶颈） | 921600 bps |
| 端侧判定延迟 | **1.2 s** | `LIE_WIN=6` 帧 @ 5 fps |
| 主机处理延迟 | **9.7 s**（n=21） | 规则 → 复核 → Agent → 落库 |
| 微信投递 | **8.5 s**（n=14） | 网关固有成本，非 bug |
| 端到端 | **19.4 s**（WebSocket 路径 11.0 s） | 全链路 |
| 一次告警成本 | **9 904 token / ¥0.0125~0.025** | 复核 2 874 + Agent 7 030 |
| 快路径命中率 | **29.8%** | 215 条 confirmed 中 score ≥ 0.55 者 |

---

## 已知边界（未验证，汇报时必须标注）

这个项目**不给 precision / recall 百分比**——样本是 1 位老人、几次动作，任何百分比都没有统计意义。

| 项 | 状态 |
|---|---|
| 跌倒检测准确率 | 无标注集、无 ground truth，只有 80 条**人工构造**关键点的融合评测（躺沙发 8/20 判对） |
| 人脸识别 | 模型能跑（512 维 / 40ms），但 `faces` 库为空，未做真人验证 |
| 微信送达 | `deliveries.status='sent'` 对微信只能读作「网关受理」，拿不到送达回执，已改为 `submitted` 语义 |
| 小程序 | 只过 `node --check`，未真机跑过；是 20 s 轮询拉取，不是推送 |
| 躺床 / 沙发长时间停留 | 未测 |
| 二次跌倒信号 `repeat_fall` | 阈值由历史数据反推，无真摔样本校准 |

更多细节见 `docs/FallCare-技术文档.md` 与工作记忆里的「已知窟窿」清单。

---

## 文档

| 文档 | 内容 |
|---|---|
| `docs/FallCare-技术文档.md` | 14 章 56 节：全流程、传输数据、协议、方法 |
| `docs/diagrams/` | 技术架构图 / 代码地图（18 个文件定位）/ 全流程时序图 |
| `docs/board-recovery.md` | 板子挂了怎么救（实测 6 种卡死形态） |
| `docs/中期修改指导方案_20261128.md` | 逐项到「改哪个文件第几行」的改造规程 |

---

## 许可

个人项目，未定 License。`refs/board/hw/` 下的正点原子 PDF 与引脚表版权归厂商，未包含在本仓库。
