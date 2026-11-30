# FallCare 端云协同家庭看护系统 · 技术文档

| 项 | 值 |
|---|---|
| 版本 | v1.0（2026-11-17） |
| 适用代码 | 本仓库当前 HEAD（`edge-k230d/ai_mix.py` 1316 行 / `server/` 819+696+666+589+359+309 行） |
| 配图 | `docs/diagrams/01-技术架构图.svg`、`02-代码地图.svg`、`03-全流程时序.svg`（或打开 `架构与代码地图.html`） |
| 口径 | 所有数值标注来源：**实测** / **代码常量** / **未验证**。没有标注「实测」的性能数字，都是设计值或估计值 |

> 本文不写"预计""有望"。凡是没跑过的，一律进第 13 章「已知限制」。

**目录**

| 章 | 内容 | 大概在回答什么 |
|---|---|---|
| 一 | 系统定位与设计取舍 | 为什么这么切、能力边界在哪 |
| 二 | 总体架构 | 三层怎么摆、几条数据通路 |
| 三 | 端侧 | 一帧怎么跑、状态机怎么转、阈值多少 |
| 四 | 通信协议 | 传什么字节、字段什么含义、带宽多少 |
| 五 | 主机接入层 | 串口怎么读、帧怎么攒、环形缓冲 |
| 六 | 判定决策层 | 规则漏斗、Agent、裁决闸 |
| 七 | 投递与通知 | 发什么、发给谁、`sent` 为什么是假的 |
| 八 | 家属端 | 三页小程序 + 四页 Web |
| 九 | 数据模型 | 七张表、文件产物、配置项 |
| 十 | 全流程时序 | 三个真实场景逐秒走一遍 |
| 十一 | 运维 | 一键起停、上板、故障表 |
| 十二 | 实测数据 | 能说的数，以及为什么不能给百分比 |
| 十三 | 已知限制 | 缺什么、没验证什么、欠什么账 |
| 十四 | 附录 | 28 条接口、代码地图速查、术语表 |

---

## 一、系统定位与设计取舍

### 1.1 要解决的问题

独居老人在家跌倒，从发生到被发现的平均时间以小时计。市面上两类方案各有硬伤：

- **纯云端视觉**：把视频全量推到云上跑大模型。带宽吃不消（1080p 一天几十 GB），断网即失效，且隐私上家属不接受。
- **纯端侧阈值**：板子上跑个模型，超过阈值就报警。误报率极高（坐下、弯腰、躺沙发都算），家属三天就关掉通知。

本项目的取舍是**端云分工**：

| 谁 | 负责什么 | 为什么是它 |
|---|---|---|
| 端侧 K230D | 逐帧看，抓**过程**（立 → 横），出结构化判据 | 视频不出户；5 fps 全时在线不花钱；带宽只占几十 KB/s |
| 主机中台 | 场景语义裁定（沙发还是地面）、定级、投递、留证 | 有完整上下文、有历史、有大模型、能写库 |
| 家属 | 最终决策（点开画面、确认、标误报） | 系统不替家属拍板"人没事" |

一句话：**端侧负责"不漏"，主机负责"不误"，家属负责"决定"。**

### 1.2 三条不可违反的设计原则

这三条是踩过坑之后立的，代码里凡是与它们冲突的地方都算 bug：

**① 真摔告警必须硬、必须快；去噪只能去"疑似/看不清"。**

误报的代价是家属嫌烦，漏报的代价是人没了。两者不对等。所以：

- `confirmed` + 躯干实测横躺（`trunk_deg ≥ 45°`）→ 绕过计数闸、绕过模型排队，直接 L2。
- "连续 3 次才报警"这种闸门**只能套在 suspected / uncertain 上**，绝不能套在 confirmed 上——老人摔后昏迷，端侧只报 1~2 次就静止了，计数闸会把它漏掉。

**② L2 必须建立在端侧 `confirmed` 之上。**

`L2` 是"惊动家属的告警"（短信、微信、电话）。端侧自己只说"疑似"（suspected）或"看不清"（uncertain）时，主机大模型不许替它确认。代码里对应两道封顶（见 6.5）。

**③ "发出去"不等于"送达"。**

微信 OpenClaw 通道只返回 `messageId`，拿不到送达回执。这种情况 `deliveries.status` 只能写 `submitted`（网关受理），不能写 `sent`（已发送）。界面必须用灰标 + 灰字说明，不许打绿标——**不能让系统自己骗自己**。

### 1.3 能力边界（先说不能做什么）

| 不能做 | 原因 | 影响 |
|---|---|---|
| 半身 / 远景判定 | 端侧只在「全身入画 + 框高 ≥ 80 px」时出判定；半身时髋点缺失，状态机整段跳过 | **静默漏报**：日志一片 `st=0` 看着"正常"，其实没在看 |
| 躺床 / 躺沙发区分 | 端侧测不到躯干角（`trunk=-1`）时只能靠大模型单帧判断 | 已用 `trunk≥45` 时序 hold 缓解，但躺着不动超过 60 s 会掉锁存（未测） |
| 给 precision / recall | 只有 1 个测试者、几次动作，样本量不够 | 汇报时不许给百分比 |
| 人脸识别验收 | `data/` 下人脸库为空，46 MB 模型根本不加载 | 只能"画框"，不能"认人" |
| 微信/短信真送达 | ClawBot token 已于 2026-06 失效；短信未接入 | 唯一的实证出口是本地 webhook sink |
| 小程序真机运行 | 只过了 `node --check` 与开发者工具 | 真机未验证 |

---

## 二、总体架构

### 2.1 分层

```
┌─────────────────────────────────────────────────────────────┐
│ ③ 家属端     小程序三页 / Web 四页 / 通知出口（webhook·微信）  │
├─────────────────────────────────────────────────────────────┤
│ ② 主机中台   FastAPI :8787                                   │
│    A 接入层   SerialBridge → FrameParser → Receiver/CameraHub │
│    B 判定层   risk → review → agent → 裁决闸 → _emit_alert     │
│    C 投递层   dispatch → notify（4 通道）                     │
│    D 存储层   SQLite + 帧文件 + JSON 配置                      │
├─────────────────────────────────────────────────────────────┤
│ ① 端侧       K230D：双通道 ISP → 4 模型 → 状态机 → 帧编码      │
└─────────────────────────────────────────────────────────────┘
        UART4 921600 8N1（事件上行 / 指令下行，同一条线）
```

### 2.2 两条数据通路

**通路 A：事件上行（板子 → 主机 → 家属）**

```
摄像头 → 推理 → 状态机跃迁 → EVT + THB（串口）→ 解析 → events 表
                                        ↓
                              守护进程 pending() 取件
                                        ↓
                       规则定级 → 视觉复核 → Agent 裁定 → 裁决闸
                                        ↓
                              alerts 表 → dispatch → notify
                                        ↓
                              家属端轮询/推送看到告警 + 回放
```

**通路 B：指令下行（主机 → 板子）**

```
家属打开实时画面 → GET /api/camera/live?on=1 → CameraHub.set_live(True)
                                        ↓
                           串口写 "LIVE1" → 板子 stream_live=True
                                        ↓
                            板子回 "ACK LIVE 1"，并开始逐帧推 FRM
```

### 2.3 部署形态（当前实测环境）

| 角色 | 实体 | 连接 |
|---|---|---|
| 端侧 | 正点原子 DNK230D（K230D 板，板型 `k230d_canmv_atk_dnk230d`） | USB 三接口：COM3 REPL / COM5 大核 msh / COM4 数据口 |
| 主机 | Windows 11 + Python 3.12（conda 环境 `fallcare`） | 监听 `0.0.0.0:8787` |
| 家属端 | 微信开发者工具（小程序）+ 浏览器（Web 看板） | 局域网 `http://192.168.86.2:8787` |
| 存证 | 本地 webhook sink | `127.0.0.1:8899` |

一台笔记本同时承担"主机"和"演示终端"。没有云。

---

## 三、端侧（K230D）

### 3.1 为什么是 K230D

选它因为三件事同时满足：板载 KPU 能跑 3~4 个模型、有双通道 ISP（一路给屏一路给推理）、MicroPython 上手快。代价是**ISP 参数一个都调不了**（`set_auto_whitebal` / `set_auto_exposure` / `set_saturation` / `set_brightness` / `set_contrast` / `set_auto_blc` / `get_exposure_us` 全部返回 `not support ... now`），画质只能靠环境光。

### 3.2 双通道 ISP（格式互斥）

代码位置：`edge-k230d/ai_mix.py` L494–600。

| 通道 | 分辨率 | 格式 | 用途 |
|---|---|---|---|
| chn0 | 640×480 | RGB565 | JPEG 编码（上送 / 上屏） |
| chn1 | **640×360** | RGBP888 | KPU 模型输入 |

两个坑，都写进代码注释了：

1. **chn1 必须是 640×360**。改成 320×180 时 falldown 模型输出 0 框——不是精度下降，是完全不出框。
2. **`to_numpy_ref()` 返回的是 CHW 不是 HWC**。chn1 RGBP888 → `(3,H,W)`，chn0 RGB565 → `(H,W,2) uint8`。按 HWC 写会切错维，算出假数据（曾经因此得出"模型全坏"的错误结论）。

### 3.3 模型调度（推翻原设计的部分）

原计划"按需加载、用完卸载"省内存，实测证明不可行：模型加载一次 3.5 s，推理才 42 ms。**常驻才是对的**。

| 模型 | 尺寸 | 单帧耗时（实测） | 作用 |
|---|---|---|---|
| `pose` | 3.6 MB | 42 ms | 17 关键点 → 躯干角、头髋关系 |
| `falldown` | — | 43 ms | 跌倒框 + Fall 分数（pad=140） |
| `face_detection_320` | 571 KB | 10 ms | 人脸框 + 五官 |
| `face_recognition` | 46 MB | 39 ms | 512 维特征（**库空则整段不加载**） |

常驻三/四个模型共占 MMZ ≈ 49.4 MB，**不占 Python 堆**（所以 `gc.mem_free()` 一直是 3.87 MB，别拿它判断模型有没有泄漏）。

人脸识别库空时不加载 46 MB 模型，省 3.5 s 启动和 46 MB MMZ——没有库的识别毫无意义，这是"能不能认人"这个能力开关的天然位置。

### 3.4 一帧的节拍

```
读 chn0/chn1 → pose(42ms) → falldown(43ms) → face(10ms)
   → 画骨架/框（34ms）→ 状态机 → 按需 JPEG(36ms) → 按需 UART(150~160ms)
```

实测合计 ≈ **144 ms/帧 ≈ 6.9 fps 上限**；三模型 + 屏 + 推流全开时稳定 **5.0 fps**，堆 3.87~3.89 MB 不降。

**UART 占单帧 66%**（150~160 ms 传一张 7.4 KB 的 JPEG）——这是真瓶颈，不在推理。所以做了"按需推流"：

- 家属点开实时画面 → 主机下发 `LIVE1` → 板子每帧都发 `FRM`
- 没人看 → 只在事件期间（suspected/confirmed/uncertain）推帧，其余时间把 UART 时间还给推理

### 3.5 端侧判定状态机

代码位置：`ai_mix.py` L875–1105。对外状态 `st`：

| st | 语义 | 上游含义 |
|---|---|---|
| 0 | NORMAL | 无事 |
| 1 | SUSPECTED | 疑似，报 L1 |
| 2 | CONFIRMED | 确认跌倒，报 L2 |

**核心思想：摔倒是"过程"不是"状态"。**

老版本用"三条几何证据任一命中"判体位异常，有三个致命问题：框宽高比不看关键点置信度（两条腿入画就能凑出扁框）、没有时间维度（静止侧坐 = 横框 = 判摔倒）、两路"独立信号"其实都在看"人横不横"（不构成交叉验证）。整套删掉重写。

新规则两条腿，缺一不可：

1. **空间**：人体框是横的（`宽/高 ≥ WH_LYING = 1.30`）
2. **时间**：最近 `UPRIGHT_KEEP_MS = 4000 ms` 内，这个框曾经是竖的（`宽/高 ≤ WH_UPRIGHT = 0.95`）

静止侧坐从来没有"竖 → 横"的跃迁，永远进不了报警。

#### 3.5.1 躺地锁存（`fall_latched`）

**为什么需要它**：实测"站着 → 蹲下 → 躺平"，端侧 33.6 s 报 suspected，**4.2 秒后自己降回 NORMAL**，人还在地上躺了 26 秒。三条闸叠加导致：

- 闸一：`credible` 要 pose 背书，人躺平后 pose 恰好丢人 → 整帧被否决
- 闸二：`fall_latched` 依赖 `model_sig`，模型给 0.0 就永不锁存
- 闸三：`UPRIGHT_KEEP_MS=4000` 过期后，越躺越"正常"

修法不是调参，是**补一条独立通路**：框连续横着（`LIE_WIN=6` 帧窗内至少 `LIE_WIN_HITS=4` 帧是横的）就足以建立锁存，不看 pose、不看模型分、不受 4 秒窗口限制。但仍要求"直立过"的历史（`t_upright > 0`），否则本来就躺在地上的人上电第一帧就被判摔倒。

锁存的两条出口：

| 出口 | 条件 | 动作 |
|---|---|---|
| 站起来了 | 连续 `UP_RELEASE_N=3` 帧框宽高比 ≤ `UP_RELEASE_WH=0.80` | 解除锁存，`t_sig = now - HOLD_MS` 让降级立即跟上 |
| 超时 | `LATCH_MAX_MS = 60 s` 内没再看到"横躺的本人" | 解除锁存，同理立即降级 |

**关键修复（BUG-059）**：锁存未解除期间，每一帧都续命 `t_sig = now`，**不再要求当帧 `lie_ok` 成立**。原写法 `if fall_latched and lie_ok: t_sig = now` 会在躺地 pose 丢人时断掉续命，`HOLD_MS=3s` 到期逐级降级，6 秒后 `st` 从 2 掉到 0，前端如实显示"正常"。

> 这是整个项目最危险的一个 bug：家属看到"跌倒"→ 一小会变"正常"→ 以为没事 → 不去看。实测修复后 `st=2` 连续保持 **29.3 秒**（235.7 s → 265.0 s），中间有一帧 `trunk=-1 / wh=1.81 / unc=no_box`（pose 完全丢人），`st` 依然是 2。

#### 3.5.2 `lie_credible`：`deg is None` 不是"角度大"

```python
lie_credible = (deg is not None and deg >= TRUNK_VETO_DEG) or fall_score >= FALL_SCORE
```

`deg is None` 表示"没算出来"，**绝不能当放行条件**。半身坐沙发时 pose 出 30 分但髋点全缺（`肩髋=(0.09,0.47,0,0)`），如果按"没算出来 = 不否决"处理，就会误报。

#### 3.5.3 框横 ≠ 人横

falldown 出的是**检测框**，半身凑近镜头会把它撑成 `wh=1.75` 的扁框。所以加了躯干角否决：

```python
if body_h and deg is not None and deg < 45:
    body_u = True    # 人其实立着，只是框被撑宽
```

实测：站着 `trunk=0~5°`，躺地 `75~90°`，坐着 `40~60°`。取 45 有余量，也不会误伤坐姿（坐姿本来就该落 uncertain，不该直接报警）。

#### 3.5.4 "看不清"上报（`uncertain`）

端侧自己没把握时（关键点缺失、半身、光照差），不上报 suspected 也不沉默，而是发 `stage=uncertain` + `crd=0` + `why=<原因>`。主机**只把它当线索**，落 L0 或最多 L1（见 6.5）。

被 `why` 标记的情形包括 `no_box` / `lying_no_history` / `too_far` 等。其中 `lying_no_history`（一直躺着，没见过直立）反过来会**抑制周期性补报**——整夜躺床上会一直横着，周期补报能刷几百条。

### 3.6 阈值表（`ai_mix.py` L101–233）

| 常量 | 值 | 含义 |
|---|---|---|
| `FALL_SCORE` | 0.35 | 模型 Fall 类分数门槛（官方 demo 用 0.30，这里略严） |
| `FALL_STRONG` | 0.50 | 到这个分数，即使 pose 没找到人也不否决 |
| `WH_LYING` | 1.30 | 框宽/高 ≥ 此值算"横着" |
| `WH_UPRIGHT` | 0.95 | 框宽/高 ≤ 此值算"立着" |
| `UPRIGHT_KEEP_MS` | 4000 | 记住多久之前"立着"过（跃迁窗口） |
| `LIE_WIN` / `LIE_WIN_HITS` | 6 / 4 | 躺地判据的观察窗与命中数（5 fps ≈ 1.2 s） |
| `LIE_CONFIRM_MS` | 5000 | **已弃用**（原"锁定后撑多久升确认"） |
| `LATCH_MAX_MS` | 60000 | 锁存超时 |
| `UP_RELEASE_WH` / `UP_RELEASE_N` | 0.80 / 3 | 解除锁存要求"明显竖着"且连续 3 帧 |
| `TRUNK_VETO_DEG` | 45 | 躯干角小于此值否决"横躺"判据 |
| `MIN_BOX_H` / `MIN_BOX_W` | 80 / 50 | 框尺寸下限，太小直接忽略 |
| `HOLD_MS` | 3000 | 状态保持时长（无新证据后多久开始降级） |
| `CONF_DUP_MS` / `QUIET_RESET_MS` | 5000 / 5000 | 重复 confirmed 去重 / 静默复位 |
| `STRM_BURST_MS` | 90000 | 事件期间最多连续推流 90 s |
| `HBT_EVERY` | 30 帧 | 心跳周期（4.4 fps 下 ≈ 6.8 s） |

### 3.7 板载屏

ST7701 640×480，背光 GPIO5。只叠英文标签（`NORMAL` / `FALL` / `p=0.86`）——板端可能没有中文字库，写中文会变成方块。

**硬约束**：`Display.show_image()` 必须在 `sensor.run()` 之后调用，否则永久阻塞、Ctrl-C 无效，只能物理 RESET。这条写在开发记录里，别再踩。

---

## 四、通信协议（K230D ↔ 主机）

### 4.1 物理层

| 项 | 值 |
|---|---|
| 端口 | UART4，GPIO48(TX) / GPIO49(RX) |
| 波特率 | **921600** |
| 帧格式 | 8 数据位 / 无校验 / 1 停止位（8N1） |
| 流控 | 无硬件流控 |
| 在主机侧 | `COM4`（`.env` 的 `FALLCARE_PORT`） |

### 4.2 帧格式（行头 + 可选二进制体）

串口没有包边界，所以用"行头 + 定长体"自描述：

| 帧 | 格式 | 方向 | 说明 |
|---|---|---|---|
| `EVT` | `EVT <json>\n` | 上行 | 事件帧，一次判定跃迁 |
| `THB` | `THB <seq> <len>\n<len 字节>` | 上行 | 缩略图，必须紧跟对应 EVT |
| `HBT` | `HBT <json>\n` | 上行 | 心跳，不需要 ACK |
| `FRM` | `FRM <seq> <len>\n<len 字节>` | 上行 | 预览帧（实时画面用） |
| `SNP` | `SNP <seq> <len>\n<len 字节>` | 上行 | 抓拍帧 |
| `ACK` | `ACK <seq>\n` / `ACK LIVE 1\|0\n` | 双向 | 事件确认 / 推流指令回执 |
| 下行 | `LIVE1` `LIVE0` `RST` | 下行 | 开推流 / 关推流 / 整板复位 |

**分流在主机侧做**（`server/serial_bridge.py` L40–46）：
- `EVT/THB/HBT` → `Receiver` → 数据库（事件语义）
- `FRM/SNP` → `CameraHub`（只留最新一帧，**不落 events 表**）

预览帧每秒十来张，塞进 events 表纯粹是灌垃圾。

### 4.3 字段字典

#### 4.3.1 `EVT` 载荷（`ai_mix.py` L1130–1175）

```json
{
  "seq": 12345,
  "dev": "k230d",
  "ts": 275892,
  "type": "fall",
  "stage": "confirmed",
  "score": 0.377,
  "who": "unknown",
  "whosc": 0.0,
  "crd": 1,
  "why": "",
  "ev": {
    "p_fall": 0.377,
    "trunk_deg": 74.6,
    "head_below_hip": 0,
    "leg_ext": 0,
    "frames": 15,
    "n_person": 1,
    "body_wh": 1.58,
    "fell_from_upright": 1,
    "upright_ago_ms": 40223
  },
  "track": 1,
  "bbox": [120, 80, 360, 420]
}
```

| 字段 | 类型 | 含义 | 主机怎么用 |
|---|---|---|---|
| `seq` | int | 进程内自增，重启归零 | **唯一去重键**（同 session 内） |
| `ts` | int | **端侧开机毫秒**，不是 Unix 时间 | **不要当 epoch 用**（曾导致通知时间全是 1970） |
| `stage` | str | `normal/suspected/confirmed/uncertain` | 定级的硬前置条件 |
| `score` | float | falldown 的 Fall 类分数 | 快速通道判据（≥0.55） |
| `crd` | 0/1 | 端侧对本次判定的把握 | `crd=0` 只当线索 |
| `why` | str | 看不清的原因码 | 写进告警 `rule_why` 溯源 |
| `ev.trunk_deg` | float | 躯干偏离垂直线的角度，**-1 = 没算出来** | 时序证据的核心（≥45） |
| `ev.body_wh` | float | 人体框宽/高 | 判定"横没横" |
| `ev.fell_from_upright` | 0/1 | **上电后是否直立过**（全局历史标记） | ⚠️ **不能用来判"刚摔"** |
| `ev.upright_ago_ms` | int | 距最近一次直立多久 | 参考，不单独定级 |
| `bbox` | [x1,y1,x2,y2] | 人体框 | 裁图、取帧定位 |

> **`fell_from_upright` 的坑**：它是"上电后是否直立过"，不是"这次动作是不是从站到躺"。躺沙发的人几分钟前也站过，标记恒为 1。用它判"刚摔"必误报（BUG-054）。真正能区分真摔与躺沙发的，是 `trunk_deg` **有没有真实数值**：真摔时端侧算出了 76.9°/90°，躺沙发时关键点被靠背遮挡算不出（-1）。

#### 4.3.2 `HBT` 载荷（`ai_mix.py` L672–691）

```json
{
  "seq": 12350, "fps": 4.4, "mem": 3763968,
  "pose": 42, "sig": 1, "conf": 87, "face": 10, "kpc": 17,
  "st": 2, "sc": 0.45, "pc": 1, "fc": 0,
  "who": "unknown", "whosc": 0.0, "recc": 0, "recms": 0,
  "bwh": 1.58, "bok": 1, "crd": 1,
  "unc": "", "uncc": 0,
  "bh": 0, "bu": 0, "lat": 1, "live": 0, "lc": 0,
  "trunk": 74.6, "wh": 1.58, "vert": 0.3
}
```

| 字段 | 含义 |
|---|---|
| `st` | 当前对外状态 0/1/2 —— **前端显示"正常/疑似/跌倒"只认这个** |
| `trunk` | 当前躯干角，-1 表示没测到 |
| `bwh` / `bok` | 框宽高比 / 框是否可信 |
| `lat` | 锁存是否挂起（`fall_latched`） |
| `live` | 板子是否处在常推模式（回显主机的 LIVE 指令） |
| `unc` | 当前"看不清"原因码 |
| `mem` / `fps` | 堆余量 / 窗口帧率 |

主机侧 `CameraHub.set_ai_state()`（`camera.py` L228）把 `st` 转成实时姿态供前端读。**为什么必须走 HBT 而不是查 events 表**：端侧只在状态跃迁时发 EVT，恢复时一条都不发——"刚摔完爬起来"在 events 表里看不见，谁查库都会以为还在摔。

### 4.4 可靠性

| 机制 | 实现 |
|---|---|
| 去重 | 主机按 `(session_id, seq)` 唯一约束，重传的 EVT 只记一次；重复 THB 只是同名文件再写一遍 |
| 重传 | `uart_tx.py` 的 `send_event` 发完等 ACK，超时重发整块（EVT+THB），三次失败落盘 spool |
| 补传 | spool 文件本身就是一段合法帧流，补传时直接回放给 `serial_log.py`，不需要另写格式 |
| 坏帧 | `Receiver` 计 `bad_count`，但**只计数不逐条打印**（串口错位时一行二进制能切出三四十个"行"，7 fps = 每秒两百多次 IO，会把 HTTP 线程饿死，反过来拖慢串口） |
| 拔线 | `SerialBridge` 后台线程自动重连，`reset()` 丢掉旧会话的帧（否则新会话看着像"还活着"） |

### 4.5 带宽预算

| 项 | 数值 |
|---|---|
| 单张 JPEG | 7.4 KB（实测，640×480 q≈70） |
| 事件期间 | 5 fps × 7.4 KB ≈ **37 KB/s** |
| 正常态 | 0（不推帧，只有 HBT ≈ 300 B / 6.8 s） |
| 实时画面 | 取决于 `camera_max_fps`（默认 12），实测 5 fps 时 ≈ 37 KB/s |
| UART 有效载荷 | 921600 bps ÷ 10 bit/字节 ≈ 92 KB/s，实际用掉约 40% |

---

## 五、主机接入层

### 5.1 线程模型

```
主线程        FastAPI / uvicorn（协程）
 ├─ 串口线程   SerialBridge.run()   ← 阻塞读 UART，绝不等待
 ├─ 守护线程   watch_and_triage.py  ← 每 3 s 取 pending()，串行 triage
 ├─ 投递线程   dispatch.start_watcher() ← 每 5 s 扫超时投递
 ├─ 钉帧线程   capture_event() 内的 run() ← 等 3 s 后取窗口写盘
 └─ 日报定时   report.schedule_daily() ← 每天 08:00
```

**一条铁律：串口线程里不许做任何耗时操作。** 它每秒要吞五帧、四十几 KB。在收包线程里 sleep 两秒等"后段帧"，等于把 UART 读缓冲撑爆——帧会真的丢，连带把事件后面的画面一起弄没。所以钉帧、投递、模型调用全部甩到别的线程。

**SQLite 用单连接**：串口线程写库、HTTP 线程读库共用 `STATE["conn"]`（`check_same_thread=False`）。SQLite 自己会串行化，量级（几 QPS）完全够。

### 5.2 分帧解析

`server/serial_bridge.py` L48–63：按文件路径动态加载 `tools/serial_log.py` 里的 `FrameParser`。

```python
spec = importlib.util.spec_from_file_location("fallcare_serial_log", str(path))
```

为什么这么绕：目录名 `family-guardian` 带连字符，不能作为包 import。好处是**解析逻辑只有一份**，PC 收包工具和服务端不会各写一遍然后慢慢走偏。

### 5.3 入库分流（`Receiver`，L64–166）

| 帧 | 动作 | 失败处理 |
|---|---|---|
| `EVT` | `db.insert_event()`，唯一约束冲突则 `dup_count+1` | 仍记住 `seq → event_id`，因为后面可能跟一条 THB |
| `THB` | 写 `data/thumbs/{sid}_{seq}.jpg`，回填 `events.thumb_path` | 缩略图先于事件到达 → 不丢，记 `bad_count` |
| `HBT` | 更新 `CameraHub` 实时姿态 + 存 `last_hbt` | 异常吞掉，不影响主链路 |
| `BAD` | `bad_count+1`，前 5 条和每 500 条打印一次 | — |

### 5.4 环形缓冲与按需推流（`CameraHub`，`camera.py` L46–180）

- **200 帧环形缓冲**（≈40 s ≈1.5 MB，纯内存不落盘）。存在的理由：EVT 到达时手里只有"最新一帧"，而判断一个人是摔倒、蹲下还是自己躺到沙发上，靠的是那几秒的**过程**。只送一张定格照给大模型，等于让它看照片猜动作。
- **按需推流**：`set_live(on)` 下发 `LIVE1/LIVE0`，8 秒无 viewer 自动关（`_stream_guard`）。家属可能只是切了个 App 又回来，所以关的时候留缓冲，别立刻断。
- `status()` 返回 `live/age_s/fps/latest_seq/bad/seq_gaps/stream_on/posture`。注意 **`live` 不能当"板子挂了"的判据**——按需推流下没人看时它天然是 false。板子死活看串口状态和 HBT 心跳。

### 5.5 事件钉帧（`capture_event`，L402–486）

| 参数 | 值 | 说明 |
|---|---|---|
| 窗口 | `confirmed/suspected` 前 3 s、`uncertain` 前 6 s | 按 stage 分档 |
| 后段 | 3 s | 等事件之后的画面 |
| 执行 | 开线程，先 sleep 3 s 再取 `window()` | 绝不阻塞串口 |
| 过滤 | 只保留 `_ai_onset_ts - 0.5s` 之后的帧 | 减 0.5 s 是给心跳延迟留余量 |

**为什么要 onset 过滤**：家属正开着实时画面时，环形缓冲里前面全是正常画面。不过滤的话会把几十秒"人好好站着"一起钉进回放——需求要的是「疑似 → 跌倒」这一段。

**BUG-059 的连带修复**：`_ai_onset_ts` 不能在 `st` 掉回 0 的瞬间清空。原代码 `elif new_st <= 0 and prev_st > 0: self._ai_onset_ts = 0.0` 会让躺地 pose 丢人导致的降级把 onset 抹掉，过滤失效，钉出 164 帧（其中 130 帧是正常画面）。现在记 `_ai_onset_normal_at`，超过 `ONSET_HOLD_S=120 s` 才认这一轮真的结束。

> 实测对比：修复前 ev1256 = 156 帧（-39.9 ~ +2.8 s）；修复后 ev1257~1263 = 23~37 帧（-6.0 ~ +3.0 s），真摔 ev1265 = 13 帧。

---

## 六、判定决策层

### 6.1 漏斗总览

```
events 表一条新记录
   ↓
[1] 规则定级 risk.classify()        纯查表，~1 ms
   ↓
[2] 无证据拦截 blind_no_evidence    uncertain + 无截图 → 不问模型
   ↓
[3] 二次复核 _auto_review           规则说 needs_review 且单帧分不高 → 先看一眼图
   ↓
[4] 快速通道 fast-path              confirmed + score ≥ 0.55 → 直接 L2，不问模型
   ↓（否则）
[5] Agent 裁定                      LangChain create_agent + DeepSeek，6~10 s
   ↓
[6] 裁决闸                          四道门，规则是下限
   ↓
[7] _emit_alert                     合并 / 静默 / 误报抑制 / L0 占位
   ↓
alerts 表 → 异步投递
```

### 6.2 规则定级（`server/risk.py` L100–204 + `data/risk_rules.json`）

**先到先得，首个命中即返回。** 这条规则很关键：新增 stage 的规则必须插在 `R-FALL-LOW` 之前，否则永远轮不到（曾被兜成 L1）。

12 条规则（顺序即优先级）：

| # | rule_id | L | 条件 | 说明 |
|---|---|---|---|---|
| 1 | `R-FALL-VISION` | 2 | confirmed + 复核 verdict=fall + conf ≥0.75 | 两条独立证据同向 |
| 2 | `R-FALL-ALONE-ELDER` | 2 | confirmed + 独居 + 年龄 ≥ 阈值 | 档案缺失则不命中（不编数据） |
| 3 | `R-FALL-HIGH` | 2 | confirmed + score ≥ 0.55 | 快速通道 |
| 4 | `R-FALL-TEMPORAL` | 2 | confirmed + `trunk_deg ≥ 45` | **躯干实测横躺** |
| 5 | `R-FALL-MID` | 1 | confirmed | 待复核 |
| 6 | `R-FALL-UNCERTAIN` | 0 | uncertain | 端侧看不清，仅记录 |
| 7 | `R-FALL-LOW` | 1 | suspected / 低分 | 疑似 |
| 8 | `R-STILL-LONG` | 1 | still + 时长 | 长时间无动作 |
| 9 | `R-BED-EXIT-NIGHT` | 1 | bed_exit + 夜间 | 夜间离床 |
| 10 | `R-CLUTTER` | 0 | clutter | 地面杂物 |
| 11 | `R-PRESENCE` | 0 | presence | 画面里有人 |
| 12 | `R-DEFAULT` | 0 | `*` | 兜底 |

**规则表按 mtime 热加载**：改 JSON 不用重启进程。

**`_match()` 支持的字段**：`type` / `stage` / `min_score` / `max_score` / `min_duration_s` / `temporal.min_trunk_deg` / `night` / `min_age` / `alone_only` / `verdict` + `min_verdict_conf`。

**`min_score` 别按单帧置信度卡**：端侧 score 中位数只有 0.42（`FALL_SCORE=0.35`）。卡 0.85 会把真摔全漏掉——`R-FALL-HIGH` 的 `min_score` 就是从 0.85 降到 0.55 的（BUG-047）。正确做法是**信任 `stage`**，分数只做快速通道的加速判据。

### 6.3 视觉复核（`server/review.py` L154–257）

| 项 | 值 | 理由 |
|---|---|---|
| 帧数 | `MAX_FRAMES = 5` | 多帧看过程 |
| `detail` | `low` | 单图封顶 1024 token |
| 排序 | 按 `frames_ts` 相对时间 | 告诉模型先后顺序 |
| 返回 | `verdict` / `confidence` / `trajectory` | `trajectory=already_down` 表示"全程躺着，没看到站→倒" |
| 协议 | OpenAI 兼容 HTTPS → DeepSeek | 换模型只改 `.env` |

**成本实测**：单图 450 tokens / 3791 ms vs **5 帧 1410 tokens / 2696 ms**。多帧比单图还快——因为 5 张 1024 封顶的小图，比一张大图的总像素还少。这条结论推翻了"多帧一定更贵"的直觉。

### 6.4 Agent 裁定（`server/agent.py` L188–283、L527–565）

用 LangChain 1.x 的 `create_agent` + `init_chat_model`，`recursion_limit=16`。

**系统提示词把职责定成"值班长"，不是"看图的人"**：

> 你是家庭看护系统的值班长（dispatcher）。端侧摄像头已经给出结构化判据，你的工作不是重新看图判断"倒没倒"，而是决定"要不要惊动人、惊动谁"。

五个工具：

| 工具 | 作用 |
|---|---|
| `read_event()` | 读当前事件的完整判据（类型/阶段/分数/p_fall/躯干角/头髋/持续帧数/轨道/时序证据） |
| `read_history(minutes=30)` | 读最近 N 分钟事件时间线，判断是否重复跌倒、活动是否突然消失 |
| `read_profile()` | 读住户档案（姓名/年龄/独居/病史/跌倒史），缺失返回默认值 |
| `inspect_image()` | 多帧视觉复核，最多调一次 |
| `finalize(level, action, reason)` | 必须且只能调一次，`reason` 是给家属看的一句话（20 字内） |

**兜底**：模型挂了 → `rule-fallback`，用规则级别 + 模板话术，永远有输出。这是"永远不能因为大模型抽风就不报警"的工程化表达。

### 6.5 裁决闸（`agent.py` L560–650）

四道门，逐条都有实战教训：

#### ① 规则是下限

```python
if d["level"] < base:
    if not _not_fall_overrule:      # 模型没有 not_fall 证据
        d["level"] = base           # 拉回规则级别
```

模型可以上调，但不许"凭空"把 confirmed + 高分降成"没事"。

#### ② 时序 hold：`trunk ≥ 45°` 时 `not_fall` 不许压级

```python
_has_temporal_evidence = isinstance(_trunk, (int, float)) and _trunk >= 45.0
if d["level"] < base:
    if _not_fall_overrule and _has_temporal_evidence:
        d["level"] = base           # 端侧实测横躺，交家属
```

**语义**：端侧用姿态关键点**实测**到"人横了"，这是比大模型看单帧图更硬的物理证据。大模型说"我没看到站→倒的过程"（因为它只拿到躺地后的帧），不能因此把 L2 压成没事。

**反向**：`trunk = -1`（关键点缺失，端侧没测到）时，`not_fall` **可以**压级——"躺沙发"的解释成立，端侧 confirmed 本身可能只是横框误判。实测 ev924 躺沙发 `trunk=-1` → L1，不再误报。

阈值 45 必须与 `risk_rules.json` 的 `R-FALL-TEMPORAL.temporal.min_trunk_deg` 一致（曾出现 15 s vs 10 s 的分叉）。

#### ③ `suspected` 封顶 L1

```python
if _stage == "suspected" and d["level"] >= 2:
    d["level"] = 1
```

实测 915：`suspected` + 旧单帧 verdict=fall 0.92 → 模型直接给 L2。端侧明明只说"疑似"，主机却因为一张旧图拍板短信微信告警——越权。

#### ④ `uncertain` 封顶 L1

```python
if _stage == "uncertain" and d["level"] >= 2:
    d["level"] = 1
```

实测 1180：`uncertain` + `trunk=-1`（端侧连"这是不是完整的人"都拿不准），但带了 thumb → `blind_no_evidence` 闸没拦住 → `inspect_image` 多帧判 fall 0.78 → 模型 finalize 给 L2。

**端侧自己都说"看不清"，主机凭什么在模糊画面上拍板"这是跌倒"？**

#### 附加：无证据不问问模型

```python
blind_no_evidence = (stage == "uncertain" and not ev.get("thumb_path"))
if blind_no_evidence:
    use_llm = False
```

端侧说判不了、手上又一张图都没有时，问模型等于让它猜，猜出来还得由家属买单。等钉帧完成、thumb 有了再放行。

#### 文案覆盖（BUG-053）

时序 hold 抬级时，`reason` 必须覆盖成时序语义。否则会出现"L2 告警配一句『已复核为误报，人站立无碍』"，家属直接懵。

```python
if result.get("temporal_hold") or (d["level"] >= 2 and rk.get("rule_id") == "R-FALL-TEMPORAL"):
    d["reason"] = "端侧实测躯干横躺（%.0f°），判定跌倒，请立即确认住户状态" % _trunk
```

### 6.6 告警整形（`_emit_alert`，L343–462）

落库前四件事：

| 动作 | 规则 | 为什么 |
|---|---|---|
| **同类合并** | 同 `track` + `merge_window_s=300` 窗口内只留一条 | 一次跌倒会连续产生 ev1235/1239/1240…，不合并家属会被刷屏 |
| 级别方向 | `max(旧, 新)`，**只升不降** | L2 之后来一条 L1 不能把告警降级 |
| 合并字段 | 同步更新 `event_id` / `merged_events` / `rule_id` / `rule_why` / `reason` | 只更新文字会让溯源错乱（BUG-056/057） |
| 排除 L0 | `level > 0` 才能当合并目标 | L0 占位 `channel='none'`，真告警被它吸收就永远不推送 |
| 静默时段 | `quiet_hours` 内延迟到早上 | 夜间误报会把人吓醒 |
| 误报抑制 | 同 track 在 `false_alarm_suppress_s=600` 内标过误报 → 降级 | 家属已明确说"这不是事" |
| **L0 也落库** | `level=0, channel='none'` 占位 | 否则守护进程的 `pending()` 永远判"未处置"→ 死循环（BUG-052） |

### 6.7 分级响应与延迟

| 路径 | 触发 | 耗时（实测） |
|---|---|---|
| 快速通道 | confirmed + score ≥ 0.55 | **秒级**（不进队列、不问模型） |
| Agent 正常 | 需要语义裁定 | 6~10 s（含视觉复核） |
| 兜底 | 模型失败 | 与规则同（~1 ms） |

**守护进程的优先级插队**（`tools/watch_and_triage.py::pending()`）：

```sql
ORDER BY CASE WHEN stage='confirmed' AND trunk_deg>=45 THEN 0
              WHEN stage='confirmed' THEN 1
              WHEN stage='suspected' THEN 2
              ELSE 3 END, id
```

原因：守护进程串行处置、每条要调 LLM 6~10 s。队里堆了 53 条噪音时，FIFO 会让真摔排在后面等 **2 分 24 秒**（实测）。

同时 `pending()` 必须排除 `merged_events` 里出现过的事件（JSON 精确解析，不用 `LIKE '%1239%'`，否则 11239 会被误伤），否则同一事件被 triage 两次、白烧一轮 LLM（BUG-060）。

---

## 七、投递与通知

### 7.1 预案（playbook）

`data/playbooks.json` + `dispatch.ensure_playbooks()` 启动时灌库。每条预案定义：收件层级、每层等待时限、文案模板。

按 `(type, stage, level)` 选预案（`db.pick_playbook`）。

### 7.2 层级与升级

```
child（子女）──超时──> doctor（家庭医生）──超时──> community（社区）
```

- 每条投递写 `deliveries` 时带 `deadline_at`
- `dispatch.start_watcher(interval=5.0)` 每 5 s 扫 `due_escalations`，超时未 ack 就升下一层
- 到顶仍无人确认 → 追加「已到最高层级」，**不再升级**
- 级别方向同样只升不降

**依赖 `status` 的地方必须同时认 `sent` 和 `submitted`**（BUG-064 连带面）：`due_escalations` 只认 `sent` 的话，微信那条永远升不上去。同类还有 `mark_false_alarm` / `ack_alert` / `report.py` 的日报统计。

### 7.3 通道适配器（`server/notify.py`）

| 通道 | 实现 | 成功状态 | 能证明什么 |
|---|---|---|---|
| `webhook` | `POST` JSON `{"msgtype":"text","text":{"content":...}}` | `sent` | **真送达**（对端回 `errcode:0`） |
| `weixin` | `openclaw message send` CLI | `submitted` | 只有网关受理，**没有送达回执** |
| `console` | 打印到日志 | `sent` | — |
| `mock` | 不发送，只记 | `sent` | 测试用 |

**`RECEIPT_UNCONFIRMED = {"weixin"}`** → `success_status()` 返回 `submitted`。前端灰标「已交网关」+ 灰字「网关已受理，但拿不到送达回执」，绝不打绿标。

**回环地址必须 `trust_env=False`**：httpx 默认吃 `HTTP_PROXY`，本机是 `127.0.0.1:56886` 的沙箱代理，发往 `127.0.0.1:8899` 的请求会被代理截走，报 `HTTP 502 upstream connect failed` 或 `WinError 10054`——两种错同源。外网真群机器人仍走系统代理。

### 7.4 外发通道现状（必须如实说）

| 通道 | 状态 | 证据 |
|---|---|---|
| 本地 webhook sink | ✅ **已实证** | `dispatch(conn, cfg, 934, force=True)` → 103 ms，sink 落盘完整正文 |
| 微信 ClawBot | ❌ **未通** | 返回 `messageId` + `dryRun:false` + exit 0，但家属一条没收到；`~/.openclaw/.../*.json` 的 `savedAt` 停在 2026-06-24 |
| 短信 | ❌ 未接入 | — |

**唯一可验证的外发凭证是本地 sink**（`tools/webhook_sink.py` @ `127.0.0.1:8899`，落盘 `data/webhook_sink.log`，收到即回 `{"errcode":0}`）。

换成真通道只改一行：

```
FALLCARE_WEBHOOK_URL=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx
```

`notify.py` L187 会用它覆盖所有 webhook 型通道的 target，`dispatch` 一行不用动。

---

## 八、家属端

### 8.1 微信小程序（三页）

| 页面 | 文件 | 职责 |
|---|---|---|
| 告警列表 | `pages/alerts/alerts.js`（365 行） | 列表 + 实时姿态 + 20 s 轮询 |
| 事件详情 | `pages/detail/detail.js`（353 行） | 判据、抓拍图、前后帧回放、投递状态 |
| 日报 | `pages/report/report.js`（127 行） | 日/月报卡片 |

**关键实现细节**：

1. **是轮询不是推送**：`setInterval(() => this.refresh(true), 20000)`。开发者工具一关，什么都收不到。汇报时不能说"实时推送"。
2. **实时画面 200 ms 一张**（`LIVE_INTERVAL = 200`）。之前挂在 `refresh()` 里，20 秒才取一张，比放 PPT 还慢 20 倍。
3. **回放用 13 张 `image` 叠层只切 `opacity`**，不用 `video`——避免被当监控录像。按 `frames_ts` 的真实差值播（夹在 200~700 ms），播一轮不循环。时间角标放**右上角**（左上被端侧烧的 `NORMAL` 挡住）。
4. **地址写死局域网 IP**（`app.js` 的 `LAN_BASE = http://192.168.86.2:8787`）。换电脑要改这一行。
5. **投递状态渲染**：`submitted` 用灰标「已交网关」+ 灰字说明，`sent` 才是绿标。

### 8.2 Web 看板（四页）

| 页面 | 行数 | 用途 |
|---|---|---|
| `index.html` | 506 | 投屏主界面：WS 实时事件 + 告警 + 统计 |
| `live.html` | 305 | 实时画面（MJPEG `<img>` 长连接） |
| `replay.html` | 394 | 事件回放（投屏 / 逐帧） |
| `preview.html` | 242 | 抓拍预览与联调 |

Web 走 `WebSocket /ws`（`index.html:323`），比小程序快，演示时用这个。

### 8.3 三种取数方式（别混）

| 方式 | 实现 | 延迟 | 适用 |
|---|---|---|---|
| 拉取 | `GET /api/alerts` | ≤20 s | 小程序 |
| 推送 | `WS /ws` | 秒级 | Web 看板 |
| 视频 | `GET /api/camera/stream`（MJPEG multipart） | ~200 ms | 实时画面 |

---

## 九、数据模型

### 9.1 SQLite 七张表（`server/db.py` L29–158）

| 表 | 主键 | 作用 | 关键字段 |
|---|---|---|---|
| `events` | id | 端侧上报的每一条事件 | `UNIQUE(session_id, seq)`（去重键）、`stage`、`trunk_deg`、`received_at`、`thumb_path`、`raw` |
| `verdicts` | id | 大模型复核记录 | `UNIQUE(event_id, reviewer)`、`verdict`、`confidence`、`latency_ms`、`raw` |
| `alerts` | id | 告警（家属看到的） | `level`、`channel`、`rule_id`、`rule_why`、`event_id`、`false_alarm` |
| `sessions` | id | 每次串口会话 | `evt_count`、`thumb_count`、`bad_count`、`dup_count` |
| `playbooks` | id(text) | 应急预案 | `match_type`、`match_stage`、`recipients`、`escalate_after_s`、`template` |
| `deliveries` | id | 投递台账 | `status`、`deadline_at`、`escalated_from`、`payload`、`error` |
| `reports` | id | 日报/月报 | `metrics`（SQL 算的）、`summary`（模型写的）、`verify` |

**两个容易踩的点**：

1. `alerts.merged_events` 不在 `SCHEMA` 里，是 `_migrate()` 补的列（老库没有）。查这个字段前先确认库已迁徙。
2. `alerts.event_id` 指向**最新**那条事件，旧事件收进 `merged_events`。按 `event_id` 反查才准，**不能看列表顺位**（曾把 905 当成 908）。

### 9.2 文件产物

| 路径 | 内容 |
|---|---|
| `data/fallcare.db` | SQLite 主库 |
| `data/thumbs/{sid}_{seq}.jpg` | 缩略图 + 钉帧（回放用） |
| `data/risk_rules.json` | 规则表（热加载） |
| `data/contacts.json` | 联系人与其通道 |
| `data/playbooks.json` | 预案 |
| `data/webhook_sink.log` | 本地 sink 收到的原始报文 |
| `logs/notify.log` | 通知发送记录 |
| `data/board_live.log` | 板子串口日志（部署时） |

### 9.3 配置项（`.env` → `config.Settings`）

| 键 | 默认 | 说明 |
|---|---|---|
| `FALLCARE_PORT` | 自动探测 | 数据口，实测 **COM4** |
| `FALLCARE_BAUD` | 921600 | 必须与板子一致 |
| `FALLCARE_HTTP_PORT` | 8787 | HTTP 端口 |
| `DEEPSEEK_API_KEY` | — | 从 `.env` 读，**不要写进文档/截图** |
| `FALLCARE_MODEL` | `deepseek-flash`（代码默认） | `.env` 里实际是 `deepseek-chat` |
| `FALLCARE_SCORE_HIGH` / `_MID` | 0.85 / 0.60 | **旧量纲残留**，现在只被 `rule_level()` 兜底分支用 |
| `FALLCARE_WEIXIN_CHANNEL` | `openclaw-weixin` | OpenClaw 通道名 |
| `FALLCARE_WEBHOOK_URL` | 空 | 填了会覆盖所有 webhook target |
| `FALLCARE_DISPATCH` | 1 | 0 = 只落库不投递（离线回放用） |
| `FALLCARE_REPORT_HOUR` | 8 | 日报生成时点 |

`merge_window_s=300`、`escalate_interval_s=5.0`、`camera_max_fps=12.0` 等参数都在 `Settings` 里，可用环境变量覆盖。

---

## 十、全流程时序（三个真实场景）

### 10.1 场景 A：真摔（端侧实测横躺）

**输入**：老人站着 → 倒地 → 躺 10 秒。

```
t+0.0s   端侧：框 0.34（竖）→ 记录 t_upright
t+2.5s   端侧：框 1.58（横），6 帧窗内 4 帧命中 → 建立 lie 锁存
         躯干角 74.6° ≥ 45° → credible 成立 → stage = confirmed
t+2.5s   EVT{seq, stage:confirmed, score:0.377, ev:{trunk_deg:74.6, body_wh:1.58}}
         THB <seq> <len> + 7.4 KB JPEG（紧跟其后）
t+2.6s   主机 SerialBridge 读到 → FrameParser 切帧 → Receiver
         insert_event()（seq 唯一）→ events.id = 1265
         on_event 回调 → Hub.publish（WS 立刻推给看板）
         capture_event(stage="confirmed") 开线程
t+3.0s   守护进程 pending() 取到 ev1265
         优先级 CASE：confirmed + trunk≥45 → 排队序号 0（插到所有噪音前面）
t+3.1s   risk.classify() → R-FALL-TEMPORAL（L2, playbook=fall_high）
         needs_review = false → 不进 _auto_review
t+3.2s   fast = (base>=2 and score>=0.55) → 0.377 不满足 → 走 Agent
t+3.2s   agent.invoke()：read_event → read_profile → finalize(2, ...)
         （若调 inspect_image：5 帧 1410 tokens / 2.7 s）
t+6.0s   裁决闸：d.level = 2 = base，无需改动
         reason 覆盖为「端侧实测躯干横躺（75°），判定跌倒…」
t+6.1s   _emit_alert()：无同类告警 → 新建 alert 930
         level=2, channel='sms+wechat', rule_id=R-FALL-TEMPORAL
t+6.2s   _dispatch_async → dispatch：playbook fall_high → child 层
         render 文案 → deliveries 两行（weixin / webhook）
t+6.3s   notify：webhook 103 ms OK（sent）／weixin 7.6 s（submitted）
t+6.3s   alert930 完成，端到端 **约 9 秒**（实测 21:36:43 → 21:36:52）
t+9.0s   钉帧线程写盘：12~13 帧（-0.7 ~ +3.0 s），thumb 回填 events.thumb_path
t+30s    家属点开小程序 → GET /api/alerts → 看到 L2 + 回放
         点「我已知晓」→ POST /api/alerts/930/ack → deliveries 置 acked
```

**这条链上每一环的失败模式**：

| 环节 | 失败表现 | 排查 |
|---|---|---|
| 板子判定 | 半身 → 静默，日志 `st=0` | 看 `body_wh` 与 `n_person` |
| UART | `bad` 涨 / `seq_gaps` 涨 | 查波特率、线序、供电 |
| 守护进程 | events 有、alerts 没有 | **`watch_and_triage` 没起**（最常见） |
| 规则 | 落到 R-DEFAULT/L0 | 规则顺序、`stage` 拼写 |
| 投递 | `failed` | 通道配置、代理 |

### 10.2 场景 B：躺沙发（误报抑制）

```
端侧：人走到沙发 → 坐下 → 躺下
      框变横（wh=1.75），但 pose 髋点被靠背遮挡 → trunk_deg = -1
      lie 锁存仍建立（连续横框）→ stage = confirmed
主机：R-FALL-MID → L1（不是 L2，因为没有 trunk 实测）
      视觉复核：verdict = not_fall，trajectory = already_down
      裁决闸：
        d.level(0) < base(1)
        _not_fall_overrule = True
        _has_temporal_evidence = False（trunk=-1 → 不是数字）
        → 允许压级 → L0/L1
结果：家属看到「疑似跌倒 · 证据不足」或什么都不看到
```

实测 ev924：`trunk=-1` → L1 `R-FALL-MID`，不再误报 L2。

### 10.3 场景 C：看不清（`uncertain`）

```
端侧：只看到半身 / 光线太暗 → 关键点缺失
      stage = uncertain, crd = 0, why = "no_box", trunk = -1
主机：risk → R-FALL-UNCERTAIN → L0（只记录）
      blind_no_evidence = (uncertain and 无 thumb) → 不问模型
      _emit_alert(level=0, channel='none') → 落 alerts 占位
结果：守护进程认为已处置（LEFT JOIN 命中）→ 不会死循环
      家属列表 level>0 过滤 → 看不到这条
```

若钉帧完成、thumb 有了再 triage：`inspect_image` 可能判 fall 0.78，但 `uncertain` 封顶 L1 兜住。

---

## 十一、运维

### 11.1 一键起停

```bat
启动全链路.bat            :: 双击：停旧三进程 + 开三个独立窗口
启动全链路.bat keep       :: 只补缺，不杀旧的
启动全链路.bat stop       :: 只停
启动全链路.bat -y         :: 跑完不暂停（脚本调用）
```

三个窗口：后端 8787 / 守护进程 triage / webhook sink 8899。关窗即停对应服务。

**这个 bat 有三个必须知道的坑**：

1. **必须存 GBK + `chcp 936`**。存 UTF-8（哪怕配 `chcp 65001`）会让 cmd 按字节偏移读错行，中文尾巴被当命令执行，行被从中间截断。
2. **外部命令一律全路径**。PATH 里混进 Git Bash 时，`timeout /t` 会被 GNU `timeout` 顶掉（`invalid time interval`），`find` / `findstr` 会被 MSYS 版抢走。
3. **端口检查别用 `netstat | findstr`**（受 PATH 与中文状态列影响），改用 `TcpClient` 轮询。取接口里的中文要用 `WebClient` + `Encoding::UTF8`——默认的 `Invoke-RestMethod` 对无 charset 的 JSON 按 ISO-8859-1 解析，必然乱码。

### 11.2 部署板子

```bash
python tools/board_deploy.py edge-k230d/ai_mix.py --log data/board_live.log
```

流程：等 `>>>` → 写文件 → `machine.reset()` → 等 USB 重新枚举（~1.7 s）→ 重开串口 → 起跑。

成功特征：字节数/段数 + 端口回来 + 三模型就绪 + 报 fps。

**日志末尾的 `[TIMEOUT] 3600s 到点` 和后台任务的 `exit code 2` 是采集超时，不是部署失败**。以板子 fps 和后端 seq 为准。

**每轮开跑前必须整板复位，绝不加 `--no-reset`**——同一个 boot 跑第二轮，首帧必卡死在 C 层。

### 11.3 常见故障

| 现象 | 首查 |
|---|---|
| 有 events 没 alerts | 守护进程没起（`watch_and_triage`） |
| 家属端看不到 | 后端没起 / 局域网 IP 变了 / 开发者工具没开 |
| 实时画面卡住 | `stream_on=false`（8 s 无 viewer 自动关） |
| 躺着显示"正常" | 已修（BUG-059）；若复现看 `fall_latched` 是否被提前解除 |
| 回放一大半是正常画面 | onset 过滤失效 / stage 分档没生效 |
| 通知时间 1970 | 用了 `ev["ts"]`（端侧开机毫秒）而非 `received_at` |
| 本地回调 502 / 10054 | `HTTP_PROXY` 劫持回环，改 `trust_env=False` |
| 串口 `PermissionError(13)` | 有进程卡在驱动里，杀不掉，只能等驱动超时或拔插 |

---

## 十二、实测数据

### 12.1 性能（2026-11-16 实测）

| 指标 | 值 | 条件 |
|---|---|---|
| 端侧整机帧率 | **5.0 fps** | 三模型 + 屏 + 事件推流 |
| 端侧帧率（带 uncertain 上报） | 3.2~3.5 fps | 画面里有人时 |
| 单帧耗时 | 144 ms | pose 42 + fall 43 + face 10 + JPEG 36 + 绘制 |
| UART 单帧 | 150~160 ms | 占单帧 66% |
| Python 堆 | 3.87~3.89 MB | 稳定不降 |
| 单帧 JPEG | 7.4 KB | 640×480 q≈70 |
| 模型加载 | pose/fall/face ≈3.5 s，face_rec 3488 ms | 启动一次 |
| 人脸特征 | 39~43 ms / 张，512 维 | — |
| 视觉复核（5 帧） | 1410 tokens / 2696 ms | detail=low |
| 视觉复核（单图） | 450 tokens / 3791 ms | 对照 |
| 端到端告警（快速通道） | **≈9 s** | ev1265 → alert930（21:36:43→52） |
| 端到端告警（含 Agent） | 6~10 s + 排队 | — |

### 12.2 关键验证（真摔 ev1265）

| 项 | 值 |
|---|---|
| 端侧判定 | `confirmed`，trunk = 45.3° |
| 规则 | `R-FALL-TEMPORAL` → L2 |
| 告警 | alert930，`sms+wechat`，9 秒 |
| `st` 保持 | **29.3 秒**（修复前 6 秒） |
| 钉帧 | 13 帧（-0.7 ~ +3.0 s） |

### 12.3 不能给的数

- 跌倒 precision / recall：**样本不足**（1 人、几次动作），不许给百分比
- 误报率：同上
- 人脸识别准确率：库空，没跑过

---

## 十三、已知限制与未验证项

### 13.1 硬限制（设计如此，不是 bug）

1. 半身 / 远景不判定 → 静默漏报
2. ISP 参数不可调 → 夜间画质靠环境光
3. 无云 → 断网时家属端看不到（板子仍会判定，数据留在本地库）

### 13.2 未验证（汇报必须标）

| 项 | 状态 |
|---|---|
| 躺床 / 躺沙发是否稳定误报 | 只测过 1 次躺沙发（ev924，L1 不误报） |
| 躺 60 s 以上是否掉锁存 | 未测 |
| 时序阈值 15 s 的普适性 | 只有单个真摔样本校准 |
| 小程序真机 | 只过 `node --check` + 开发者工具 |
| 人脸识别 | 库空，一次没验收 |
| 微信/短信真送达 | 未通 |
| `no_box` 持续 16.3 s 未入库 | 待查 |
| 多人大场景 | 未测（`track` 恒为 1） |

### 13.3 技术债

| 项 | 说明 |
|---|---|
| `ai_mix.py` 的 `main()` 780 行 | 巨型函数，行号只是导航，真正边界靠注释块和变量名 |
| `.env` 里 `SCORE_HIGH=0.85/MID=0.60` | 旧量纲残留，仅兜底分支用 |
| 历史告警 #586~#637 | 带旧后缀「｜同类事件合并」，未清理 |
| `frontend` 无构建 | 纯静态 HTML + 原生 JS，没打包 |
| 未做鉴权 | 局域网内任何人可访问 8787 |

---

## 十四、附录

### 14.1 接口清单（28 条，`server/api.py`，819 行）

全部裸 HTTP，无鉴权、无版本号、无分页游标（只有 `limit`）。默认监听 `0.0.0.0:8787`。

**健康与配置**

| 方法 | 路径 | 行 | 说明 |
|---|---|---|---|
| GET | `/api/health` | 285 | 中台是否活着。返回 `bridge` 连接态、串口名、板子最后心跳龄 |
| GET | `/api/config` | 296 | 脱敏后的配置快照（不含 key、不含 webhook 地址） |
| GET | `/api/stats` | 309 | 库内计数：事件 / 告警 / 会话 / 投递 |

**事件**

| 方法 | 路径 | 行 | 参数 / 说明 |
|---|---|---|---|
| GET | `/api/events` | 371 | `type` `stage` `session_id` `since_min`(1~43200) `limit`(1~500) |
| GET | `/api/events/{event_id}` | 387 | 单条全字段 |
| GET | `/api/events/{event_id}/frame/{idx}` | 398 | 钉帧第 idx 张 JPEG。家属端回放读这串 |
| GET | `/api/events/{event_id}/thumb` | 417 | 缩略图（列表用，省流量） |
| POST | `/api/events/{event_id}/review` | 579 | `force` `multi`。已复核且未 force 直接返回旧结论，不重复烧 tokens |
| POST | `/api/events/inject` | 632 | `type` `stage` `score` `with_thumb`。演示/联调用，造一条假事件 |

**画面**

| 方法 | 路径 | 行 | 说明 |
|---|---|---|---|
| GET | `/api/camera/status` | 439 | `live` `fps` `age_s`。`live=false` = 断流，别拿旧帧骗自己 |
| GET | `/api/camera/latest.jpg` | 448 | `max_age`（秒）。断流返回 **503**，不回过期图 |
| GET | `/api/camera/live` | 468 | `on`(1/0) `wait`(秒)。下发 `LIVE1`/`LIVE0`，开流最多等首帧 |
| GET | `/api/camera/stream` | 497 | MJPEG 连续流，`<img src>` 直接能用 |
| POST | `/api/camera/grab` | 518 | `review_it` `ctx`。抓一帧，可选立刻送视觉复核 |

**会话与报告**

| 方法 | 路径 | 行 | 说明 |
|---|---|---|---|
| GET | `/api/sessions` | 362 | 最近 N 次上电会话（`limit` 1~100） |
| GET | `/api/reports` | 314 | `period`(day/month) `limit`(1~100) |
| GET | `/api/reports/latest` | 322 | 最新一份，没有就 **404**——不偷偷生成 |
| POST | `/api/reports/generate` | 331 | `period` `date`(YYYY-MM-DD，默认昨天) |
| GET | `/api/reports/{report_id}` | 354 | 单份报告 |

**告警与投递**

| 方法 | 路径 | 行 | 说明 |
|---|---|---|---|
| GET | `/api/alerts` | 667 | `limit`(1~200)。小程序 `alerts.js` 每 20 s 轮这条 |
| GET | `/api/alerts/{alert_id}` | 672 | 单条，带事件快照 |
| POST | `/api/alerts/{alert_id}/ack` | 685 | 确认。**必须同时把 deliveries 标 acked**，否则升级巡视继续升级 |
| POST | `/api/alerts/{alert_id}/false-alarm` | 697 | `note`。标误报，回流当负样本 |
| GET | `/api/alerts/{alert_id}/deliveries` | 721 | 通知台账：发给了谁、走哪个通道、成没成 |
| POST | `/api/alerts/{alert_id}/dispatch` | 728 | `force`。手工重投，排查"为什么没发出去"的入口 |

**Agent 与推送**

| 方法 | 路径 | 行 | 说明 |
|---|---|---|---|
| GET | `/api/agent/triage/{event_id}` | 739 | 走一次完整分级处置。`langgraph` 缺库时降级为规则版 |
| WS | `/ws` | 755 | 服务端推送：新事件、告警、画面帧。前端不用轮询时用它 |
| GET | `/` | 781 | `web/index.html`（看板首页） |

**四类前端取数方式对照**

| 前端 | 取数方式 | 代价 |
|---|---|---|
| `web/index.html` | `fetch` 轮询 + `/ws` 推送 | 局域网内最实时 |
| `web/live.html` | `/api/camera/stream` MJPEG | 持续占带宽，看的时候才开 |
| `miniprogram/pages/alerts` | `setInterval(refresh, 20000)` 纯轮询 | **拉取不是推送**，关掉就什么都没有 |
| `miniprogram/pages/detail` | `/api/events/{id}/frame/{idx}` 逐帧拉 | 13 帧 ≈ 100 KB |

### 14.2 代码地图速查

行号为当前仓库实测（`wc -l` + `grep -n` 核对）。**代码一改行号就漂，检索时以函数名为准、行号为辅。**

**端侧（K230D，MicroPython）**

| 文件 | 总行 | 找什么 → 去哪 |
|---|---|---|
| `edge-k230d/ai_mix.py` | 1316 | 全部端侧逻辑都在这一个文件 |
| | | L58–233 配置区（所有可调常量） |
| | | L321–396 `trunk_deg()` `geom_diag()` `body_metrics()` 几何量 |
| | | L875–1105 状态机 `stage` / `fall_latched` / `lie_ok` |
| | | L1106–1180 EVT 事件组装 |
| | | L1278–1316 `_run()` 主循环 |
| `edge-k230d/uart_tx.py` | 239 | 行协议实现：`EVT` `THB` `HBT` `FRM` `SNP` `ACK` 的封包 |
| | | L85–141 `class UartTx` 初始化与 `_write`（整包写完）/ `_spool`（图体分片） |
| | | L142–186 `send_event()` `send_heartbeat()` |
| | | L187–231 `feed_rx()` 收 ACK、`tick()` 重传未确认事件 |
| `edge-k230d/fall_fusion.py` | 444 | 早期融合判决（现役是 ai_mix，这个留作对照与回归） |
| | | L103–165 `trunk_geometry / leg_extension / head_below_hip` 三个物理判据 |
| | | L166–288 `class FallJudge`：帧窗计数 + 冷却，`feed()` 出 stage |
| | | L289–444 `make_seq / evaluate / demo_trace`：合成序列回归，不用上板 |
| `edge-k230d/face_reg.py` | 297 | 端侧人脸注册：站镜头前实时采，不用拷图进板子 |
| | | L1–72 头部说明「为什么每人存 5 张而不取平均」 |
| | | L89–269 `main()`：采集 → 提特征 → 落盘 `name__i.bin` |

**主机判定链路（按数据流顺序）**

| 文件 | 总行 | 找什么 → 去哪 |
|---|---|---|
| `server/serial_bridge.py` | 324 | L1–120 `Receiver`：串口读、按 `\n` 分帧、`THB` 二进制段拼装 |
| | | 120–324 分发：EVT 入库、HBT 提心跳、FRM 进环形缓冲 |
| `server/camera.py` | 589 | 帧环形缓冲（200 帧 ≈ 40 s ≈ 1.5 MB）、钉帧窗口、`LIVE1/LIVE0` 下发 |
| `server/risk.py` | 309 | L100–163 `_match()`：单条规则匹配（含 `temporal` 分支） |
| | | L164–204 `classify()`：**先到先得**，首个命中即返回 |
| `server/agent.py` | 696 | L106–152 `_auto_review()`：复核前置拦截 |
| | | L153–187 `rule_level()`：兜底定级 |
| | | L188–286 `_build_tools()`：五个工具 |
| | | L343–462 `_emit_alert()`：落库 + 合并 + 异步投递 |
| | | L466–665 `triage_event()`：Agent 主流程 |
| | | **L560–650 裁决闸四道门** |
| `server/review.py` | 318 | 视觉复核：抽 5 帧、拼 prompt、调多模态、解析结论 |
| `server/dispatch.py` | 359 | 预案选路、层级升级、`due_escalations()` |
| `server/notify.py` | 296 | L 顶部 `RECEIPT_UNCONFIRMED={"weixin"}`、`success_status()`；各通道适配器 |
| `server/db.py` | 666 | 七张表的建表 SQL、`pending()`（含优先级插队与 `merged_events`）、合并逻辑 |
| `server/api.py` | 819 | 28 条路由；L755 `/ws` |
| `server/report.py` | 550 | 日报/月报聚合与渲染 |
| `server/config.py` | 277 | `.env` 读取与默认值 |

**Agent 五个工具（`agent.py::_build_tools`，L188–286）**

| 工具 | 用途 | 成本 |
|---|---|---|
| `read_event()` | 读事件全字段（stage / score / trunk_deg / box / 时间） | 0 |
| `read_history(minutes=30)` | 读同 track 前 N 分钟的历史事件，判断"是不是反复发生" | 0 |
| `read_profile()` | 读老人档案（作息、病史、免打扰时段） | 0 |
| `inspect_image()` | **多帧**看画面（默认 5 帧）。单帧分不清"躺地上"和"蹲着捡东西" | 1410 tokens / ≈2.7 s |
| `finalize(level, action, reason)` | 提交裁定。不给结论就一直转 | 0 |

**前端与工具**

| 文件 | 作用 |
|---|---|
| `web/index.html`（506 行） | 看板首页：事件流、告警列表、状态卡 |
| `web/live.html`（305 行） | MJPEG 实时画面 + `LIVE1/LIVE0` 开关 |
| `web/replay.html`（242 行） | 13 帧叠层回放，投屏用。时间角标在**右上角**（左上被端侧烧的 NORMAL 挡） |
| `web/preview.html`（394 行） | 单事件详情 |
| `miniprogram/pages/{alerts,detail,report}` | 家属端三页 |
| `tools/watch_and_triage.py` | **告警的实际生成者**。不起它就没有告警，演示前必起 |
| `tools/webhook_sink.py` | 本地 webhook 接收器（`127.0.0.1:8899`），验证投递链路唯一可信凭证 |
| `tools/board_deploy.py` | 部署上板：等 `>>>` → 写入 → `machine.reset()` → 等重枚举 → 起跑 |
| `tools/port_watch.py` | 等串口恢复（盯 `comports()` 消失再出现，不轮询 open） |
| `tools/posture_watch.py` | 2 Hz 采姿态 + 抓帧，看 `st` 时间线 |
| `tools/check_merge.py` | 内存库验同类合并 5 个场景 |

### 14.3 术语表

**端侧判定**

| 词 | 含义 | 坑 |
|---|---|---|
| `stage` | 端侧状态机当前态：`0 normal` / `1 suspected` / `2 confirmed` | 半身时状态机整段跳过，恒 `0`，**不是"看着正常"是"没在看"** |
| `score` | falldown 模型置信度 | 中位数只有 0.42，`min_score` 别按单帧卡 |
| `trunk_deg` | 躯干与竖直方向夹角（度） | **判"刚摔"用它，不用 `fell_from_upright`** |
| `wh` | 检测框宽高比 | 框横 ≠ 人横。半身凑近能撑到 1.75 |
| `lie_ok` | 当前帧看起来"躺着" | 必须叠 `lie_credible`（`deg` 有效或 `score` 够） |
| `lie_credible` | 躺姿**可信** | `deg is None` 是"没算出来"，不是"角度大"，绝不能放行 |
| `fall_latched` | 躺地锁存 | 锁存期不降级。出口只有站起来或 60 s 超时 |
| `fell_from_upright` | 上电后是否直立过 | **全局历史标记**，躺沙发也 =1，判"刚摔"会全错 |
| `uncertain` | 看不清（框太小 / 半身 / 遮挡） | 仍上送，但主机侧封顶 L1 |

**主机判定**

| 词 | 含义 |
|---|---|
| 规则漏斗 | `classify()` → `blind_no_evidence` 拦截 → `_auto_review` → fast-path → Agent → 裁决闸 → `_emit_alert` |
| 先到先得 | 规则表首个命中即返回。新增 stage 必须插在 `R-FALL-LOW` 之前，否则被兜成 L1 |
| 时序证据 | `confirmed + temporal(max_ago_ms=15000) → L2`。判据是 `trunk_deg≥45` |
| 裁决闸 | 四道门：①规则是下限 ②时序 hold ③suspected 封顶 L1 ④uncertain 封顶 L1 |
| 时序 hold | 有 `trunk≥45` 实测横躺时，大模型说 `not_fall` 也不许压级 |
| `pending()` | 待处置队列。**必须优先级插队**，否则真摔排在几十条噪音后面 |
| 同类合并 | 按 `track` + 时间窗合并；**不按 level 隔离**，级别只升不降，排除 L0 占位 |
| L0 / L1 / L2 | L0 静默留痕（不推送，但**必须落库**）/ L1 记录待查 / L2 立即通知 |

**投递**

| 词 | 含义 | 坑 |
|---|---|---|
| `sent` | 认为送达 | 对微信是**假的** |
| `submitted` | 网关已受理，拿不到回执 | 微信只能到这一档，前端渲染灰标「已交网关」 |
| `queued` | 已入队待发 | |
| `acked` | 家属已确认 | 必须同时更新 deliveries，否则继续升级 |
| sink | 本地 webhook 接收器 | **唯一可验证的外发凭证**，不是微信 |

### 14.4 相关文档

| 文档 | 内容 |
|---|---|
| `端云协同家庭系统-技术方案.md`（v1.3） | 方案设计、取舍论证、§5.5 待办状态 |
| `开发过程记录.md` | 开发日志 + 问题库（BUG-001 至 BUG-064，每条含现象 / 根因 / 修法） |
| `docs/board-recovery.md` | 板子砖了怎么救：USB 枚举、固件重刷、COM 口恢复 |
| `docs/diagrams/架构与代码地图.html` | **本文三张图的打包页**，双击打开，可存 PNG / SVG |
| `docs/diagrams/01-技术架构图.svg` | 三列分层 + UART 总线 + 四条数据流图例 |
| `docs/diagrams/02-代码地图.svg` | 18 个文件（端侧 4 + 主机 11 + 前端与工具 3）的功能区块与行号 |
| `docs/diagrams/03-全流程时序.svg` | 15 步，左「传什么数据」/ 中「动作」/ 右「方法与代码位置」 |
| `docs/diagrams/gen_diagrams.py` | 三张图的生成器，纯 Python 无依赖。改图改这个再跑一遍 |
| 本文 | 你要的那份「全流程 + 传什么 + 用什么方法 + 什么协议」 |

---

**文档结束。**

> 最后提醒一句：本文所有数字分三类——**实测**（带时间戳或帧数）、**代码常量**（能在文件里 `grep` 到）、**未验证**（第 13.2 节单独列出）。汇报时第三类不许说成第一类。
