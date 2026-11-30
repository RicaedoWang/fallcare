# -*- coding: utf-8 -*-
# =============================================================================
# ai_mix.py —— FallCare 端侧一体化：姿态 + 摔倒 + 人脸检测 + UART 推流
#
# 三个模型同帧流水，双通道各管一头：
#   chn0  RGB565   640x360  ->  画框/骨架/人脸框  ->  JPEG  ->  UART 上行
#   chn1  RGBP888  640x360  ->  喂三个 KPU 推理
#
# 模型分工与频率（实测耗时）：
#   yolov8n-pose        320x320  每帧      约 42 ms   17 点骨架
#   yolov5n-falldown    640x640  每 2 帧   约 43 ms   Fall / NoFall
#   face_detection_320  320x320  每 3 帧   约 10 ms   人脸框 + 5 点五官
#   face_recognition    112x112  每 15 帧  约 41 ms   512 维特征 -> 库内比对出"是谁"
#
# 人脸这一路分两层，别混为一谈：
#   检测（是谁在哪）  face_detection_320，每 3 帧，只画框
#   识别（这个人是谁）face_recognition 46MB，每 15 帧，只在 /sdcard/face_db/ 非空时启用
#   库里没 .bin 就自动退回"只画框"，不加载 46MB 模型（省 3.5 秒启动 + 46MB MMZ）
#   注册用 face_reg.py，产出 /sdcard/face_db/<名字>__<序号>.bin
#
# 跌倒判定 = 双信号融合（单靠 falldown 模型会把"坐着"判成 Fall，实测 0.59）
#   模型信号：falldown 的 Fall 类得分 >= FALL_SCORE
#   骨架证据：躯干（肩中点->髋中点）偏离垂直线角度 >= TRUNK_DEG
#   两个都成立 -> stage=confirmed（后端 L2，会推送）
#   只有一个 -> stage=suspected（后端 L1，进列表待确认）
#   这样"坐着"只会落成 suspected，不会误报 L2。
#
# 边界（写进文档，别越界说）：
#   - 上行是 JPEG 图像序列，不是视频流；帧率瓶颈在 921600 的 UART，不在算力
#   - 人脸识别阈值 0.75 是官方值，认得准不准没有标注集验证过，不许说"准确率 X%"
#   - 跌倒准确率没有标注集验证过，只有"能出框、能融合"的证据
# =============================================================================
import os
import gc
import math
import time
import machine
import ujson
import nncase_runtime as nn
import ulab.numpy as np
import aidemo
import aicube

# 人脸识别复用官方 FaceRegistrationApp：它内部封装了 umeyama 5 点仿射对齐 +
# 112x112 特征提取，那套数学（含一个手写 svd22）抄一遍既费事又容易抄错。
# append 的位置有讲究：下面 media.sensor / media.media 是星号导入，会把 sys 这个名字
# 覆盖成它们模块里的 sys，之后 sys.path 就直接 AttributeError。所以只能放在它们之前。
import sys
sys.path.append("/sdcard/examples/05-AI-Demo")

from media.sensor import *
from media.media import *
from media.display import *
from machine import FPIOA, UART, Pin
from libs.AI2D import Ai2d
from face_recognition import FaceRegistrationApp

# ============================ 配置 ============================
W, H = 640, 360             # chn0：上屏 + 推流用，RGB565
# chn1：喂模型用，RGBP888。
#
# 尺寸 = 640x360，跟 chn0 一样，**不缩放直接喂模型**。这个值是被实测逼出来的：
#   chn1 = 320x180 时，人躺在地上 falldown 输出 fall_score = 0.00（一个框都没有）；
#   chn1 = 640x360 时，同一个人同一套阈值，输出 Fall 0.20~0.63、宽高比 1.6~2.4。
# 差别只有分辨率：320x180 被放大 2 倍喂进去，人像糊成一片，模型就是认不出。
# 官方 05-AI-Demo 用的是 1280x720，我们本来就该给足。
#
# 之前以为"640x360 会把 MicroPython 堆吃到 1.06 MB 导致首帧卡死"——**这个结论是错的**。
# probe_mem / probe_mem2 实测：相机缓冲全在系统 VB 池里，Python 堆只掉 1~2 KB；
# 640x360 + 三模型 + 板载屏 + JPEG 全开，堆稳 3816 KB，单帧 144 ms。
# 当时卡死另有原因（见下面 _run 里 os.exitpoint 那段：KeyboardInterrupt 被 except Exception 吞了）。
AI_W, AI_H = 640, 360       # chn1 取流尺寸
MP = 320                    # pose / face_det 输入边长
MF = 640                    # falldown 输入边长

BAUD = 921600
TX_PIN = 48                 # GPIO48 = UART4_TXD -> CH342K RXD1（原理图实证）
RX_PIN = 49                 # GPIO49 = UART4_RXD -> CH342K TXD1
QUALITY = 32                # JPEG 质量（q32 约 13 KB，q40 约 16 KB）

WARM = 50                   # 预热帧数（skip_frames 不可用，AE 只能靠连拍收敛）

FALL_EVERY = 2              # falldown 每 N 帧跑一次
FACE_EVERY = 3              # face_det 每 N 帧跑一次
REC_EVERY = 15              # 人脸识别每 N 帧跑一次（5fps 下约 3 秒；单张脸实测 41 ms）

CONF_POSE, NMS_POSE = 0.25, 0.45
CONF_FALL, NMS_FALL = 0.30, 0.45
CONF_FACE, NMS_FACE = 0.35, 0.30

# ---------------- 人脸识别（认人，不是画框）----------------
# 用 46MB 的完整版 face_recognition.kmodel，官方例程用的就是它。mobile 版 2.78MB 没验过精度。
# 实测：模型加载 3488 ms，单张脸特征 39~41 ms，输出 **512 维 float32**（官方注释写的
# feature_num=128 是错的，别照抄），特征 norm 约 4.8~9.4，比对前必须自己归一化。
KM_REC = "/sdcard/examples/kmodel/face_recognition.kmodel"
FACE_DB_DIR = "/sdcard/face_db/"
MATCH_THRESH = 0.75         # 官方阈值：score = cos/2 + 0.5，0.75 对应 cos=0.5
REC_HOLD_MS = 8000          # 识别结果保持多久，避免每次识别之间闪回 unknown
MREC = 112                  # 识别模型输入边长

# ---------------- 判定阈值 ----------------
# 老版本那套「三条几何证据任一条命中就算体位异常」已经整段删掉了。它有三个致命问题：
#   1) E3 框宽高比不检查关键点置信度 → 只有两条腿进画面时框又宽又矮，宽高比过线，
#      拿置信度 0.07~0.22 的垃圾框判了"疑似"；
#   2) 完全没有时间维度 → 静止侧坐在地上 = 横着的框 = 判成摔倒；
#   3) 两路"独立信号"其实都在看"人体横不横"，一致不构成交叉验证。
# 新规则只有两条腿，缺一不可：
#   空间：人体框是横的（宽/高 >= WH_LYING）
#   时间：最近 UPRIGHT_KEEP_MS 内，这个框曾经是竖的（宽/高 <= WH_UPRIGHT）
# 摔倒是一个"过程"，不是"状态"。静止侧坐从来没有竖→横的跃迁，永远进不了报警。
FALL_SCORE = 0.35           # 模型 Fall 类分数门槛（官方 05-AI-Demo 用 0.30，这里略严）
FALL_STRONG = 0.50          # 到这个分数，即使姿态模型没找到人也不否决（见 credible）
WH_LYING = 1.30             # 框宽/高 >= 这个值算"横着"
WH_UPRIGHT = 0.95           # 框宽/高 <= 这个值算"立着"
UPRIGHT_KEEP_MS = 4000      # 记住多久之前"立着"过（跃迁窗口）
LATCH_MAX_MS = 60000        # 摔倒锁存后，多久看不到"横着的本人"就解除
                            # 12 秒太短：实测人躺地上动不了，框会断断续续消失，
                            # 12 秒一到锁存就掉，状态机跟着降回"正常"（BUG-043）。
                            # 人真躺下了不可能一分钟就自己爬起来，宁可多挂一会儿。

# ---- 躺地锁存（补 BUG-043：躺下 4 秒后自己变回 NORMAL）----
# 实测：站着 → 蹲下 → 躺平，端侧在 33.6 s 给 suspected，4.2 秒后自己降回 NORMAL，
# 人还在地上躺了 26 秒。三条闸叠加导致的，逐条拆过（见开发过程记录 §三）：
#   闸一 credible 要 pose 背书，人躺平后 pose 恰好丢人 → 整帧被否决；
#   闸二 fall_latched 依赖 model_sig，模型给 0.0 就永不锁存；
#   闸三 UPRIGHT_KEEP_MS=4000 过期后，越躺越"正常"。
# 修法不是调参，是补一条独立通路：**框连续横着**就足以建立锁存，
# 不看 pose、不看模型分、不受 4 秒窗口限制。直立过的历史（t_upright）仍然要，
# 否则"本来就躺在地上的人"上电第一帧就会被判摔倒。
LIE_LOCK_N = 3              # 旧口径：连续几帧横框。2026-11-16 实测证明"连续"要求太硬：
                            # 人在床上翻身、pose 丢一两帧、框短暂跳变，计数就归零，
                            # 结果躺了 6 秒才锁上，中间白掉了 1 秒 NORMAL（见 LIE_WIN_*）。
LIE_WIN = 6                 # 躺地判据的观察窗（帧）。5 fps 下约 1.2 秒
LIE_WIN_HITS = 4            # 窗内至少几帧是"横着"才算躺住。4/6 而不是 3/3：
                            # 允许窗内漏两帧，但要求多数成立——弯腰捡东西撑不了这么密
UP_RELEASE_WH = 0.80        # 解除锁存要求框"明显是竖的"。实测站着 0.34~0.50、
                            # 蹲着 0.78~0.89、只手/半身进画面 0.98 —— 0.80 正好卡在中间
UP_RELEASE_N = 3            # 连续几帧"明显竖着"才解除。单帧不算：
                            # 实测解除那一刻画面里只有一只手，端侧当成"站起来了"，
                            # 把人还躺着的告警解掉了（本次测试实证）
LIE_CONFIRM_MS = 5000       # 【已弃用 2026-11-16】原意"锁定后撑多久升确认"，现已改为
                            # 只靠 model_sig 升 confirmed（躺床误报修复），此常量不再参与判定
STRM_BURST_MS = 90000       # 事件期间最多连续推多久的帧（见推流段）。整夜躺着
                            # 会一直处于 uncertain/confirmed，不封顶就变成"没人看也在推"
MIN_BOX_H = 80              # 框高低于这个值直接忽略：人太小/太远，证据不可信
MIN_BOX_W = 50              # 框宽同理。只有"尺寸下限"，不做贴边否决（见 body_metrics）
KP_CONF = 0.30              # 关键点算可见的门槛（只用于画骨架和日志，不参与判定）
TRUNK_DEG = 50.0            # 仅日志：躯干偏离垂直线多少度
# 躯干角小于这个值，就认为人其实立着——用来否决"框被撑宽"造成的假横框。
# 实测依据：站着 0~5°（2026-11-16 日志 trunk=5 却被判 suspected），
# 躺地 75~90°。取 45 有足够余量，也不会误伤坐姿（坐着也有 40~60°，
# 那种情况本来就该落在 uncertain 而不是直接报警）。
TRUNK_VETO_DEG = 45.0
EVT_REPEAT_MS = 30000      # confirmed 持续时多久补发一次（suspected 只发一次）
# 同一次跌倒里 confirmed 的最短重报间隔。为什么需要（2026-11-16 实测）：
# 人躺在地上时 pose 会成片丢人（39 条采样 34 条 per=0），丢人的那几帧 stage 为空，
# 把"上次报过 confirmed"的记录抹掉，下一帧重新 confirmed 就再发一条——
# 家属 2.5 秒内收到两条一模一样的告警（实测 EVT#553 / EVT#554）。
CONF_DUP_MS = 5000
# stage 连续空这么久，才认为"上一段事件真的过去了"，可以清空上报记录。
# 原来是无条件立刻清，撞上上面那个 pose 抖动就会连环重报。
QUIET_RESET_MS = 5000
HBT_EVERY = 30              # 心跳帧间隔

# ---- "看不清"上报（stage=uncertain）----
# 上面两条判据在两种情况下会同时失效：人只进来了半个身子，或者离得太远。
# 那时候端侧既不说"摔了"也不说"没事"，而是整段静默——日志里 st=0 看着一切正常，
# 实际什么都没在看。这是最难发现的漏报，跟"端侧负责不漏"直接冲突。
# 所以补一条明说"我判不了"的上行：只进事件列表（L0），不惊动任何人，
# 让主机拿画面去判（见方案 §5.5）。
UNC_HOLD_MS = 2500          # 看不清要连续这么久才报，防单帧抖动刷屏
UNC_REPEAT_MS = 60000       # "看不见人"这类持续状态，同一原因最多每分钟补报一次
                            # （lying_no_history 只报状态进入那一次，不周期补发：
                            #   老人整夜躺床上会一直横着，周期补报一晚能刷几百条）

# 实时状态（HBT 的 st 字段，也是画面上那个标签的来源）
#   0 正常 / 1 疑似 / 2 摔倒
# 为什么要状态机而不是直接用当帧结论：单帧结论会抖。躺下时某一帧关键点丢了，
# 瞬时结论就掉回"无信号"，界面上"摔倒"两个字闪一下又没了，比不显示还糟。
# 所以升级立刻生效，降级要熬过 HOLD_MS 才算数。
ST_NORMAL, ST_SUSPECT, ST_CONFIRM = 0, 1, 2
HOLD_MS = 3000              # 信号消失后保持当前判定多久（两级各 3s，共 6s 恢复）

# 跑到多少帧自动收工，0 = 一直跑。
# 这不是为了省电，是为了"可验证"：死循环脚本在串口上没法优雅停止，
# 一旦 show_image 之类的 C 层阻塞发生，Ctrl-C 打不进去只能物理复位（已付两次代价）。
# 需要长时间跑就把这个值调大，或者写个 launcher 从外面改这个变量。
MAX_FRAMES = 0

# main() 里创建的 sensor / UART 存一份到模块级，_run() 的 finally 才能释放它们。
# 不加这个，收工等于什么都没释放：下一次跑 UART4 直接报 "UART 4 busy"，
# sensor 报 "sensor(2) is already inited"，只能软复位才干净。
_SENSOR = None
_UART = None

# ---------------- 板载屏（ST7701 640x480）----------------
# 顺序是死规矩：sensor.run() 之前调 show_image 会让板子永久阻塞——VO 没有
# 视频源，它等 vsync 等到天荒地老，而且卡在 C 层，os.exitpoint() 查不到，
# Ctrl-C 都打不进去，只能物理复位。这个坑付出了两次复位的代价。
DISP_ENABLE = True
DISP_H = 480                # 屏高；画面 640x360 居中，上下各留 60px
BL_PIN = 5                  # 背光 GPIO，原厂 main.py 用的就是它

# falldown 官方参数，一个都不能少
FALL_STRIDES = [8, 16, 32]
FALL_ANCHORS = [10, 13, 16, 30, 33, 23, 30, 61, 62, 45, 59, 119,
                116, 90, 156, 198, 373, 326]
FALL_LABELS = ["Fall", "NoFall"]

KM_POSE = "/sdcard/examples/kmodel/yolov8n-pose.kmodel"
KM_FALL = "/sdcard/examples/kmodel/yolov5n-falldown.kmodel"
KM_FACE = "/sdcard/examples/kmodel/face_detection_320.kmodel"
FACE_ANCHOR_FILE = "/sdcard/examples/utils/prior_data_320.bin"

# COCO 17 点
SKELETON = [(5, 6), (5, 7), (7, 9), (6, 8), (8, 10), (5, 11), (6, 12),
            (11, 12), (11, 13), (13, 15), (12, 14), (14, 16), (0, 5), (0, 6)]

# 模型空间 -> 画面空间的换算（只给 pose 用）。
# pose 的模型输入是 MP x MP = 320x320，它把 320x180 的源图**拉伸**填满（不补边），
# 所以模型坐标 y 要先压缩回源图、再放大到画面：
#   x: 模型 320 -> 画面 640           => x2.0
#   y: 模型 320 -> 源 180 -> 画面 360 => 360/320 = 1.125
# 这就是为什么两个方向不一样——不是笔误。
# falldown 走 letterbox（先补边保比例），它的框由 anchorbasedet_post_process
# 直接映射到 [W,H]，本来就是画面坐标，不经过这里。
SX = W / MP                 # 2.0
SY = H / MP                 # 1.125

BOX_COLOR = (0, 255, 0)
LINE_COLOR = (255, 128, 0)
KP_COLOR = (255, 0, 255)
FACE_COLOR = (255, 255, 0)
FALL_COLOR = (255, 0, 0)
# ============================================================


def db_load():
    """载入人脸库，返回 (names, feats)。

    库是 face_reg.py 产出的：/sdcard/face_db/<name>__<i>.bin，每个文件一个 512 维
    float32 特征。文件名按 "__" 右切一次还原人名，所以一个人可以有多个文件
    （多视角/多光照各存一份），比对时取最高分——这比把人揉成一个平均特征稳得多。

    这里预先归一化，比对时就不用每个样本都算一次 norm。
    """
    names = []
    feats = []
    try:
        fns = os.listdir(FACE_DB_DIR)
    except Exception:
        return names, feats
    for fn in fns:
        if not fn.endswith(".bin"):
            continue
        try:
            fh = open(FACE_DB_DIR + fn, "rb")
            data = fh.read()
            fh.close()
        except Exception:
            continue
        fv = np.frombuffer(data, dtype=np.float)
        if len(fv) != 512:
            continue
        nrm = np.linalg.norm(fv)
        if nrm <= 0:
            continue
        feats.append(fv / nrm)
        names.append(fn[:-4].rsplit("__", 1)[0])
    return names, feats


def db_search(fv, names, feats):
    """余弦相似度映射到 [0,1]：score = cos/2 + 0.5。这是官方 database_search 的算法。

    阈值 0.75 是官方值，对应 cos=0.5。注意它并不严格——同一件衣服、差不多的发型
    在 640x360 的模糊人脸下也可能摸到 0.6 以上，所以"认对人"这件事必须实测过才能说。
    """
    if not feats:
        return "unknown", 0.0
    nrm = np.linalg.norm(fv)
    if nrm <= 0:
        return "unknown", 0.0
    q = fv / nrm
    best = 0.0
    bi = -1
    for i in range(len(feats)):
        s = float(np.dot(q, feats[i])) / 2.0 + 0.5
        if s > best:
            best = s
            bi = i
    if bi < 0 or best < MATCH_THRESH:
        return "unknown", best
    return names[bi], best


def write_all(uart, data):
    """UART 写得下就写，写不下就截断——宁可漏帧也不能卡死整条流水。"""
    mv = memoryview(data)
    off = 0
    n = len(mv)
    while off < n:
        try:
            k = uart.write(mv[off:])
            if not k:
                break
            off += k
        except Exception:
            break
    return off


def pad_param(src, dst):
    """保持比例放进 dst 所需 padding（原图空间）。"""
    r = min(dst[0] / src[0], dst[1] / src[1])
    pad_w = (dst[0] - src[0] * r) / 2.0 / r
    pad_h = (dst[1] - src[1] * r) / 2.0 / r
    return int(pad_h), int(pad_h), int(pad_w), int(pad_w)


def trunk_deg(kps):
    """躯干偏离垂直线的角度（画面空间）。关键点不全就返回 None。

    x 要乘 SX、y 乘 SY 才是真实画面坐标。直接在模型空间算角度会偏小：
    x 被压缩了 1.78 倍（640/320=2.0 vs 360/320=1.125），躺着的人会被算成
    "斜着站"。这个坑踩过，别省这两步乘法。
    """
    if (kps[5][2] < KP_CONF or kps[6][2] < KP_CONF
            or kps[11][2] < KP_CONF or kps[12][2] < KP_CONF):
        return None
    sx = (kps[5][0] + kps[6][0]) / 2.0 * SX
    sy = (kps[5][1] + kps[6][1]) / 2.0 * SY
    hx = (kps[11][0] + kps[12][0]) / 2.0 * SX
    hy = (kps[11][1] + kps[12][1]) / 2.0 * SY
    dy = hy - sy                 # 画面 y 向下为正；站立时髋在肩下方 -> dy > 0
    dx = abs(hx - sx)
    if dy <= 0:
        return 90.0              # 髋不低于肩，基本只能是躺着
    return math.degrees(math.atan2(dx, dy))


def geom_diag(kps, box):
    """只算给日志看的几何量，**不参与判定**。

    以前这里是 geom_evidence()，会返回"命中几条"并直接喂给判定，那是误报的源头：
    框宽高比不检查关键点置信度，只有两条腿进画面时也能"命中"。
    现在它输出数字，人看着判断；机器只看下面 body_metrics() 的框几何。
    """
    d = {}

    t = trunk_deg(kps)
    d["trunk"] = t

    bw = (box[2] - box[0]) * SX
    bh = (box[3] - box[1]) * SY
    if bh > 0:
        d["wh"] = bw / bh

    if kps[0][2] >= KP_CONF:                    # 鼻子可见才有意义
        ay = None
        if kps[15][2] >= KP_CONF and kps[16][2] >= KP_CONF:
            ay = (kps[15][1] + kps[16][1]) / 2.0
        elif kps[15][2] >= KP_CONF:
            ay = kps[15][1]
        elif kps[16][2] >= KP_CONF:
            ay = kps[16][1]
        if ay is not None and bh > 0:
            d["vert"] = (ay - kps[0][1]) * SY / bh

    return d


def body_metrics(box):
    """只看人体框的几何，返回 (宽高比, 框是否可信, 是否横着, 是否立着)。

    为什么只看框、不看关键点：falldown 模型本身就是个人体检测器（Fall/NoFall
    都在框上分类），它的框比姿态模型的框稳得多，也不会因为髋点被桌子挡住而崩。
    框坐标已经是画面空间（anchorbasedet_post_process 第二组尺寸传的是 [W, H]），
    所以宽高比可以直接跟阈值比，不用再乘 SX/SY。
    """
    if box is None:
        return 0.0, False, False, False
    bw = box[2] - box[0]
    bh = box[3] - box[1]
    if bh <= 0:
        return 0.0, False, False, False
    wh = bw / bh
    # **不做"贴边就否决"**。上一版在这里设了 EDGE_MARGIN=8 的闸，结果实测躺在地上时
    # 人体框常常正好顶到画面边（Fall 0.37 的框是 [51,18,626,314]、[74,7,640,338]），
    # 全被这道闸丢掉，日志里就是"可信=0"——真摔倒反而被拒。
    # 躺着的人本来就会占满画面，贴边是正常现象，不是噪音。
    # 换成两道尺寸下限：太小的框（人太远 / 只有局部进画面）才不可信。
    ok = (bh >= MIN_BOX_H) and (bw >= MIN_BOX_W)
    return wh, ok, (ok and wh >= WH_LYING), (ok and wh <= WH_UPRIGHT)


def draw_pose(img, boxes, kpses):
    for i in range(len(boxes)):
        b = boxes[i]
        x1, y1, x2, y2 = int(b[0] * SX), int(b[1] * SY), int(b[2] * SX), int(b[3] * SY)
        try:
            img.draw_rectangle(x1, y1, x2 - x1, y2 - y1, color=BOX_COLOR, thickness=3)
        except Exception:
            pass
        kps = kpses[i]
        for a, c in SKELETON:
            if kps[a][2] >= KP_CONF and kps[c][2] >= KP_CONF:
                try:
                    img.draw_line(int(kps[a][0] * SX), int(kps[a][1] * SY),
                                  int(kps[c][0] * SX), int(kps[c][1] * SY),
                                  color=LINE_COLOR, thickness=3)
                except Exception:
                    pass
        for k in range(17):
            if kps[k][2] >= KP_CONF:
                try:
                    img.draw_circle(int(kps[k][0] * SX), int(kps[k][1] * SY), 4,
                                    color=KP_COLOR, thickness=2)
                except Exception:
                    pass


def draw_faces(img, dets, tags=None):
    """画人脸框，可选在框上方写识别出的名字。

    名字只能是 ASCII：板端字库没有汉字，画中文要么乱码要么抛异常（这条踩过）。
    所以库里的人名必须用拼音/英文，比如 laowang、owner。
    """
    for i in range(len(dets)):
        d = dets[i]
        x, y, w, h = int(d[0]), int(d[1]), int(d[2]), int(d[3])
        try:
            img.draw_rectangle(x, y, w, h, color=FACE_COLOR, thickness=2)
        except Exception:
            pass
        if tags and i < len(tags) and tags[i]:
            t = tags[i]
            # 底色必须自己铺：draw_string_advanced 的 bg_color 实测不生效
            ty = y - 34 if y >= 34 else y + h + 2
            try:
                img.draw_rectangle(x, ty, len(t) * 15 + 10, 32,
                                   color=(0, 0, 0), fill=True)
                img.draw_string_advanced(x + 5, ty + 2, 26, t, color=(0, 255, 255))
            except Exception:
                pass


def draw_fall(img, box, score):
    x1, y1, x2, y2 = int(box[0]), int(box[1]), int(box[2]), int(box[3])
    try:
        img.draw_rectangle(x1, y1, x2 - x1, y2 - y1, color=FALL_COLOR, thickness=4)
    except Exception:
        pass


# 画面上叠状态字。用英文不用中文：板端字库没有汉字，画中文要么乱码要么抛异常。
# 探一次就记住结果，不支持就永久关掉——每帧都 try/except 一次异常太贵。
_TEXT_OK = [None]


def draw_state_text(img, st_code, blind=""):
    """在画面左上角写当前判定。抓拍存证图因此自带结论，不用靠文件名解释。

    两个踩过的坑：
    1) draw_string 在这个固件已废弃，每次调用往 stdout 吐一句 "Deprecated function"，
       每帧一句能把 REPL 串口刷成噪音 → 用 draw_string_advanced。
    2) draw_string_advanced 的 bg_color 参数**实测不生效**（画出来还是透明底），
       于是黑字直接压在画面上：场景亮的时候勉强能看，换暗场景就等于没写。
       所以底色必须自己用 draw_rectangle(fill=True) 铺。黑底 + 高饱和彩字，
       在任何画面上都能读，也不依赖字库有没有粗体。
    """
    if _TEXT_OK[0] is False:
        return
    if st_code == ST_CONFIRM:
        txt, fg = "FALL", (255, 60, 60)
    elif st_code == ST_SUSPECT:
        txt, fg = "FALL?", (255, 205, 0)
    elif blind:
        # 没判出异常，但这一帧端侧其实看不清（半身 / 太远 / 髋点被挡）。
        # 必须跟"真的确认正常"区分开，否则屏幕上那个 NORMAL 是骗人的。
        txt, fg = "NORMAL?", (255, 205, 0)
    else:
        txt, fg = "NORMAL", (0, 230, 120)
    try:
        # 32 号字每个字符约 22px 宽（实测 NORMAL 六字符约 130px），按此算底板宽度
        bw = len(txt) * 22 + 20
        img.draw_rectangle(10, 10, bw, 48, color=(0, 0, 0), fill=True)
        img.draw_string_advanced(20, 16, 32, txt, color=fg)
        _TEXT_OK[0] = True
    except Exception:
        _TEXT_OK[0] = False


def main():
    # ---------------- UART ----------------
    fpioa = FPIOA()
    global _SENSOR, _UART
    fpioa.set_function(TX_PIN, FPIOA.UART4_TXD)
    fpioa.set_function(RX_PIN, FPIOA.UART4_RXD)
    uart = UART(UART.UART4, baudrate=BAUD, bits=UART.EIGHTBITS,
                parity=UART.PARITY_NONE, stop=UART.STOPBITS_ONE)
    _UART = uart
    print("[ok] UART4 @%d" % BAUD)

    # ---------------- 双通道相机 ----------------
    sensor = Sensor(width=1280, height=960)
    _SENSOR = sensor
    sensor.reset()
    sensor.set_framesize(width=W, height=H, chn=CAM_CHN_ID_0)
    sensor.set_pixformat(Sensor.RGB565, chn=CAM_CHN_ID_0)
    sensor.set_framesize(width=AI_W, height=AI_H, chn=CAM_CHN_ID_1)
    sensor.set_pixformat(Sensor.RGBP888, chn=CAM_CHN_ID_1)

    # ---------------- 板载屏（可选，失败就纯推流，不影响主链路）----------------
    disp_ok = False
    if DISP_ENABLE:
        try:
            Display.init(Display.ST7701, to_ide=False)
            # 背光不点，画面在跑屏也是黑的——这个最容易误判成"没输出"
            # FPIOA 常量不支持加法，必须用 getattr 拿真实的 GPIO5 枚举值
            fpioa.set_function(BL_PIN, getattr(fpioa, "GPIO%d" % BL_PIN))
            bl = Pin(BL_PIN, Pin.OUT, pull=Pin.PULL_DOWN, drive=7)
            bl.value(1)
            disp_ok = True
            print("[ok] 屏 ST7701 %dx%d 背光已开" % (Display.width(), Display.height()))
        except Exception as e:
            print("[warn] 屏没起来（%s），继续纯推流" % e)

    # Display.init 内部可能已经把 media buffer 建好了，这里再 init 一次会抛
    # "already inited"。吞掉就好——重复初始化不是错误，是顺序问题。
    try:
        MediaManager.init()
    except Exception as e:
        print("[info] MediaManager.init: %s" % e)
    sensor.run()
    print("[ok] chn0 %dx%d RGB565 / chn1 %dx%d RGBP888  disp=%s"
          % (W, H, AI_W, AI_H, disp_ok))

    for i in range(WARM):
        sensor.snapshot(chn=CAM_CHN_ID_0)
    print("[ok] 预热 %d 帧 gc=%dKB" % (WARM, gc.mem_free() // 1024))

    # ---------------- 模型 1：姿态 ----------------
    kpu_p = nn.kpu()
    kpu_p.load_kmodel(KM_POSE)
    ai2d_p = Ai2d(0)
    ai2d_p.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                          np.uint8, np.uint8)
    ai2d_p.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
    ai2d_p.build([1, 3, AI_H, AI_W], [1, 3, MP, MP])
    print("[ok] pose 就绪 %dx%d -> %dx%d" % (AI_W, AI_H, MP, MP))

    # ---------------- 模型 2：摔倒 ----------------
    kpu_f = nn.kpu()
    kpu_f.load_kmodel(KM_FALL)
    ai2d_f = Ai2d(0)
    ai2d_f.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                          np.uint8, np.uint8)
    # pad 的源尺寸必须是 chn1 真实尺寸 [AI_W, AI_H]，不是画面尺寸 [W, H]。
    # 这里以前写成 [W, H]，等于按 640x360 算 pad（上下各 140），
    # 却加在一张只有 180 高的图上——人像被挤成中间一条，模型基本在看黑边。
    tpad, bpad, lpad, rpad = pad_param([AI_W, AI_H], [MF, MF])
    ai2d_f.pad([0, 0, 0, 0, tpad, bpad, lpad, rpad], 0, [0, 0, 0])
    ai2d_f.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
    ai2d_f.build([1, 3, AI_H, AI_W], [1, 3, MF, MF])
    print("[ok] falldown 就绪 pad=%d/%d（letterbox 保比例）" % (tpad, lpad))

    # ---------------- 模型 3：人脸检测 ----------------
    kpu_d = nn.kpu()
    kpu_d.load_kmodel(KM_FACE)
    ai2d_d = Ai2d(0)
    ai2d_d.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                          np.uint8, np.uint8)
    fp = pad_param([AI_W, AI_H], [MP, MP])
    ai2d_d.pad([0, 0, 0, 0, fp[0], fp[1], fp[2], fp[3]], 0, [104, 117, 123])
    ai2d_d.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
    ai2d_d.build([1, 3, AI_H, AI_W], [1, 3, MP, MP])
    f_anchors = np.fromfile(FACE_ANCHOR_FILE, dtype=np.float).reshape((4200, 4))
    print("[ok] face_det 就绪 gc=%dKB" % (gc.mem_free() // 1024))

    # ---------------- 模型 4：人脸识别（库空就整段不加载）----------------
    # 库空的时候不加载 46MB 模型：省 3.5 秒启动、省 46MB MMZ，而且没有库的识别毫无意义。
    # 这也是"能不能认人"这个能力开关的天然位置——往 /sdcard/face_db/ 放 .bin 就有，
    # 清空就自动退回"只画框"。
    rec = None
    db_names, db_feats = db_load()
    if db_feats:
        t0 = time.ticks_ms()
        try:
            rec = FaceRegistrationApp(KM_REC, model_input_size=[MREC, MREC],
                                      rgb888p_size=[W, H], display_size=[W, H])
            print("[ok] face_rec 就绪 %.0f ms 库%d条/%d人 %s gc=%dKB"
                  % (time.ticks_ms() - t0, len(db_feats), len(set(db_names)),
                     sorted(set(db_names)), gc.mem_free() // 1024))
        except Exception as e:
            print("[warn] face_rec 起不来（%s），退回只画框" % e)
            rec = None
    else:
        print("[info] 人脸库为空（%s），只画框不认人" % FACE_DB_DIR)

    print("-" * 50)
    print("开跑。Ctrl-C 停。")
    print("-" * 50)

    seq = 0
    frames = 0
    t_start = time.ticks_ms()       # 帧上限收工时算平均 fps 用
    # 窗口计数放 dict：下面的 emit_hbt() 要能改它。MicroPython 里内层函数
    # 直接给外层局部变量赋值会变成"另一个新变量"，外面那个纹丝不动，
    # 用可变容器绕开这个坑。
    cnt = {"pose": 0, "sig": 0, "conf": 0, "face": 0, "rec": 0, "unc": 0,
           "win_t": time.ticks_ms(), "win_n": 0}

    last_evt_ms = 0
    last_evt_kind = ""
    last_evt_why = ""               # 上一次 uncertain 的原因码，原因变了要立刻重报
    last_conf_ms = 0                # 上次发 confirmed 的时刻。刻意不被静默清零，专治重复告警
    t_quiet = 0                     # stage 连续为空的起点，配合 QUIET_RESET_MS 用

    fall_box = None
    fall_score = 0.0
    best_box = None                 # 分数最高的人体框（不分 Fall / NoFall），只用来量形状
    best_score = 0.0
    body_wh = 0.0                   # 当帧人体框宽高比
    body_ok = False                 # 框是否可信（够大 + 没被画面边裁掉）
    body_h = False                  # 当帧是否"横着"
    body_u = False                  # 当帧是否"立着"
    face_n = 0
    n_person = 0
    # 人脸检测的原始结果要留到循环外：识别是每 REC_EVERY 帧才跑一次，
    # 得用最近一次检测的框和五官点，不能只在 FACE_EVERY 那个 if 里面用。
    rf_dets = None
    rf_landms = None
    rec_tags = None                 # 给 draw_faces 用的名字标签，跟 rf_dets 一一对应
    last_who = "unknown"
    last_who_sc = 0.0
    t_who = 0
    rec_ms = 0
    deg = None
    kpc = None
    p_diag = {}

    state = ST_NORMAL               # 对外状态，画面上那个标签就是它
    t_sig = time.ticks_ms()         # 最后一次"够强"信号的时刻，降级按它计时
    t_upright = 0                   # 最后一次看到"立着的人"的时刻（跃迁窗口的起点）
    fall_latched = False            # 确认摔倒后的锁存：人没站起来就一直保持
    t_latch = 0
    lie_hist = 0                    # 最近 LIE_WIN 帧"横着"的位图（1=横），滑窗用
    up_cnt = 0                      # 连续多少帧"明显竖着"，够 UP_RELEASE_N 才解锁存
    t_first_lie = 0                 # 这一轮横躺从什么时候开始，升 confirmed 按它计时
    # 推流开关：家属点开实时画面时由主机下发 LIVE1 打开，关掉页面后主机发 LIVE0。
    # 默认关——5 fps 的 UART 发送要吃掉单帧 66% 的时间（150~160 ms/帧），
    # 没人看的时候把这段时间还给推理，帧率立刻好看。
    # 事件期间（疑似/确认/看不清）无条件推帧，否则主机就没有回放可钉。
    stream_live = False
    t_live_cmd = 0                  # 最后一次收到推流指令的时刻，只用来打日志
    t_strm_start = 0                # 本轮"事件推流"从什么时候开始，封顶用
    t_blind = 0                     # 本段"看不清"从什么时候开始（连续计时，不是单帧）
    blind = ""                      # 本帧的看不清原因码；在循环里每帧重算
                                    # 循环前先占个位：emit_hbt 闭包读它，
                                    # 万一首帧就要发心跳，不至于 UnboundLocalError

    def emit_hbt():
        """发一条心跳，并结算这一窗口的 fps。

        状态跃迁时会主动调它（不等 HBT_EVERY 那个周期），后端才能在一帧之内
        知道"刚摔了"或"人起来了"，而不是干等三十帧。
        """
        now2 = time.ticks_ms()
        el = now2 - cnt["win_t"]
        fps = cnt["win_n"] * 1000.0 / el if el > 0 else 0
        hbt = {"seq": seq, "fps": round(fps, 2), "mem": gc.mem_free(),
               "pose": cnt["pose"], "sig": cnt["sig"], "conf": cnt["conf"],
               "face": cnt["face"], "kpc": kpc,
               "st": state, "sc": round(float(fall_score), 2),
               "pc": n_person, "fc": face_n,
               "who": last_who, "whosc": round(float(last_who_sc), 3),
               "recc": cnt["rec"], "recms": rec_ms,
               "bwh": round(body_wh, 2), "bok": 1 if body_ok else 0,
               "crd": 1 if credible else 0,
               "unc": blind,
               "uncc": cnt["unc"],
               "bh": 1 if body_h else 0, "bu": 1 if body_u else 0,
               "lat": 1 if fall_latched else 0,
               # live=1 表示家属正在看实时画面（常推）；0 表示只在事件期间推帧。
               # 主机靠这个字段回显"到底是谁在推"，省得排查时怀疑指令没到板子。
               "live": 1 if stream_live else 0,
               "lc": up_cnt,
               "trunk": round(p_diag["trunk"], 1) if p_diag.get("trunk") is not None else -1,
               "wh": round(p_diag.get("wh", 0), 2),
               "vert": round(p_diag.get("vert", -1), 2)}
        try:
            write_all(uart, ("HBT " + ujson.dumps(hbt) + "\n").encode())
        except Exception:
            pass
        print("[hbt] seq=%d fps=%.1f mem=%d st=%d pose=%d sig=%d conf=%d face=%d rec=%d | "
              "框 wh=%.2f 尺寸OK=%d 可信=%d 横=%d 立=%d 锁存=%d | 模型分=%.2f | 躯干=%s 伸展=%s | 肩髋=%s | 谁=%s(%.2f) | 看不清=%s/%d"
              % (seq, fps, gc.mem_free(), state, cnt["pose"], cnt["sig"],
                 cnt["conf"], cnt["face"], cnt["rec"], body_wh,
                 1 if body_ok else 0, 1 if credible else 0,
                 1 if body_h else 0, 1 if body_u else 0,
                 1 if fall_latched else 0, fall_score,
                 ("%.0f" % p_diag["trunk"]) if p_diag.get("trunk") is not None else "-",
                 ("%.2f" % p_diag["vert"]) if p_diag.get("vert") is not None else "-",
                 kpc, last_who, last_who_sc,
                 (blind or "-"), cnt["unc"]))
        cnt["win_t"] = now2
        cnt["win_n"] = 0
        cnt["pose"] = 0
        cnt["sig"] = 0
        cnt["conf"] = 0
        cnt["face"] = 0
        cnt["unc"] = 0
        cnt["rec"] = 0

    while True:
        # os.exitpoint() 是 CanMV 的"中断检查点"，Ctrl-C 只有在这里才生效。
        # 注意：MicroPython 里 KeyboardInterrupt 是 Exception 的**子类**，
        # 所以 `except Exception: pass` 会把 Ctrl-C 原样吞掉——这个脚本曾因此
        # 变成"跑起来就停不下来"，只能物理复位。必须单独放行。
        try:
            os.exitpoint()
        except KeyboardInterrupt:
            raise
        except Exception:
            pass

        # 串口下行指令：数据口收到 RST 就整板复位；LIVE1/LIVE0 开关实时推流。
        # 卡在 C 层时 REPL 的 Ctrl-C 进不来，RST 这条是最后的软件逃生门。
        try:
            if uart.any():
                cmd = uart.read()
                if cmd:
                    if b"RST" in cmd:
                        print("[uart] 收到 RST，复位")
                        machine.reset()
                    # 家属点开实时画面才推流。为什么要按需：
                    # 单帧 JPEG 编码 36 ms、UART 发送 150~160 ms，合计吃掉半秒里的四成；
                    # 没人看的时候纯属白烧，还会把推理帧率一起拖下来。
                    # 开/关都要回一条 ACK，主机靠它确认指令真到了板子，
                    # 而不是进了 UART 缓冲就以为成功（这条链路掉过字节）。
                    elif b"LIVE1" in cmd:
                        stream_live = True
                        t_live_cmd = time.ticks_ms()
                        write_all(uart, b"ACK LIVE 1\n")
                        print("[uart] 实时推流 ON")
                    elif b"LIVE0" in cmd:
                        stream_live = False
                        t_live_cmd = time.ticks_ms()
                        write_all(uart, b"ACK LIVE 0\n")
                        print("[uart] 实时推流 OFF")
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print("!! uart cmd:", e)

        t0 = time.ticks_ms()
        img = sensor.snapshot(chn=CAM_CHN_ID_0)
        ai_img = sensor.snapshot(chn=CAM_CHN_ID_1)
        np_in = ai_img.to_numpy_ref()

        # 首帧自检：传感器不一定接受你要的尺寸，它可能悄悄给别的。
        # 尺寸对不上时 ai2d 的 build 就已经错了，后面所有框和关键点全是垃圾，
        # 而且不会抛异常——只会"莫名其妙不准"。所以这里必须喊出来。
        if frames == 0:
            print("[size] chn0 %dx%d  chn1 %dx%d（期望 %dx%d）"
                  % (img.width(), img.height(), ai_img.width(), ai_img.height(),
                     AI_W, AI_H))
            if ai_img.width() != AI_W or ai_img.height() != AI_H:
                print("[WARN] chn1 尺寸跟期望不一致 —— 框和关键点都会不准")

        # ---------- 姿态（每帧）----------
        tp = ai2d_p.run(np_in)
        kpu_p.set_input_tensor(0, tp)
        kpu_p.run()
        out_p = kpu_p.get_output_tensor(0).to_numpy()
        res_p = aidemo.person_kp_postprocess(out_p, [MP, MP], [MP, MP],
                                             CONF_POSE, NMS_POSE)
        nbox = len(res_p[0]) if res_p[0] else 0
        n_person = nbox
        deg = None
        kpc = None
        p_diag = {}
        if nbox:
            cnt["pose"] += 1
            try:
                draw_pose(img, res_p[0], res_p[1])
            except Exception as e:
                print("!! draw_pose:", e)
            k0 = res_p[1][0]
            kpc = (round(k0[5][2], 2), round(k0[6][2], 2),
                   round(k0[11][2], 2), round(k0[12][2], 2))
            # 姿态这一路只负责画骨架 + 提供日志用的角度，**不参与判定**
            p_diag = geom_diag(res_p[1][0], res_p[0][0])
            deg = p_diag.get("trunk")

        # ---------- 摔倒（每 FALL_EVERY 帧）----------
        if frames % FALL_EVERY == 0:
            tf = ai2d_f.run(np_in)
            kpu_f.set_input_tensor(0, tf)
            kpu_f.run()
            o0 = kpu_f.get_output_tensor(0).to_numpy()
            o1 = kpu_f.get_output_tensor(1).to_numpy()
            o2 = kpu_f.get_output_tensor(2).to_numpy()
            dets = aicube.anchorbasedet_post_process(
                o0, o1, o2, [MF, MF], [W, H], FALL_STRIDES, len(FALL_LABELS),
                CONF_FALL, NMS_FALL, FALL_ANCHORS, False)
            fall_box = None
            fall_score = 0.0
            best_box = None
            best_score = 0.0
            if dets:
                for d in dets:
                    c = int(d[0])
                    sc = d[1]
                    bx = (d[2], d[3], d[4], d[5])
                    # 框几何要取"分数最高的那个框"，不管它是 Fall 还是 NoFall：
                    # 判"站着/躺着"看的是人体的形状，不是模型给的类名。
                    if sc > best_score:
                        best_score = sc
                        best_box = bx
                    if c == 0 and sc > fall_score:   # 0 = Fall
                        fall_score = sc
                        fall_box = bx

        # ---------- 人脸（每 FACE_EVERY 帧）----------
        if frames % FACE_EVERY == 0:
            td = ai2d_d.run(np_in)
            kpu_d.set_input_tensor(0, td)
            kpu_d.run()
            outs = [kpu_d.get_output_tensor(j).to_numpy() for j in range(9)]
            rf = aidemo.face_det_post_process(CONF_FACE, NMS_FACE, MP,
                                              f_anchors, [W, H], outs)
            if len(rf) == 0 or not rf[0]:
                face_n = 0
                rf_dets = None
                rf_landms = None
            else:
                face_n = len(rf[0])
                rf_dets = rf[0]
                rf_landms = rf[1]
                cnt["face"] += 1

            # 识别结果会过期。人走出画面后如果不清，屏幕上就挂着上一个名字，
            # 那比不写还糟——家属会以为刚才那个人还在。
            if rec_tags and t_who and (time.ticks_ms() - t_who) > REC_HOLD_MS:
                rec_tags = None
                last_who = "unknown"
                last_who_sc = 0.0

            # 只认"框最大"的那张脸。家属看护场景主体明确，多人时先保主目标；
            # 全认的话每多一张脸就是多 40 ms，5 fps 直接掉没了。
            if rec is not None and rf_dets and frames % REC_EVERY == 0:
                try:
                    bi = 0
                    ba = 0.0
                    for i in range(len(rf_dets)):
                        a = rf_dets[i][2] * rf_dets[i][3]
                        if a > ba:
                            ba = a
                            bi = i
                    t_r = time.ticks_ms()
                    rec.config_preprocess(rf_landms[bi])
                    fv = rec.run(np_in)
                    rec_ms = time.ticks_ms() - t_r
                    last_who, last_who_sc = db_search(fv, db_names, db_feats)
                    t_who = time.ticks_ms()
                    cnt["rec"] += 1
                    rec_tags = ["?"] * len(rf_dets)
                    rec_tags[bi] = last_who if last_who != "unknown" else "?"
                except Exception as e:
                    print("!! rec:", e)

            if rf_dets:
                try:
                    draw_faces(img, rf_dets, rec_tags)
                except Exception as e:
                    print("!! draw_faces:", e)

        # ---------- 判定：空间 + 时间，两个条件缺一不可 ----------
        # 空间：人体框是横的（躺着的样子）
        # 时间：最近 UPRIGHT_KEEP_MS 内见过这个人竖着站/坐
        #
        # 为什么必须有时间这一条：摔倒是一个"过程"。静止侧坐在地上，框也是横的，
        # 模型也会喊 Fall——单看当帧根本分不出来。只有"刚才还是竖的，现在横了"
        # 这个跃迁，才是摔倒区别于"本来就坐/躺在地上"的唯一证据。
        body_wh, body_ok, body_h, body_u = body_metrics(best_box)
        now = time.ticks_ms()

        # 框横 ≠ 人横。falldown 的框是"检测框"，不是"姿态"：凑近的半身会被撑成
        # 宽 1.75 的扁框（实测），站着的人也会被框成这样。而骨架的躯干角是准的——
        # 站着 0~10°，躺着 75~90°（实测台账）。所以只要有躯干角，就用它否决框。
        # 只在这一种情况下否决：**角很小**。角大或者算不出角（人躺在地上被挡住、
        # 髋点不可见）时一律不动，宁可放过也不误杀真摔倒。
        if body_h and deg is not None and deg < TRUNK_VETO_DEG:
            body_h = False
            body_u = True

        if body_u:
            t_upright = now                 # 记下"这个人现在立着"

        # 框可不可信，光看尺寸不够。删掉"贴边否决"之后要补一道更靠谱的闸：
        # **姿态模型有没有在画面里找到一个完整的人**。
        # 只有两条腿进画面时，falldown 的框又宽又矮、宽高比过线，但 pose 找不到人
        # ——当初那道贴边闸想挡的就是这个，现在用它挡，不会误伤"躺着占满画面"的真摔倒。
        # 例外：模型自己对 Fall 很有信心时不再要求 pose 背书——人躺在地上被桌子沙发
        # 挡住时，pose 也会掉人，这时候再要它作证就等于见死不救。
        credible = body_ok and (n_person >= 1 or fall_score >= FALL_STRONG
                                or (t_upright > 0 and (now - t_upright) <= UPRIGHT_KEEP_MS))

        model_sig = fall_score >= FALL_SCORE
        moved = credible and t_upright > 0 and (now - t_upright) <= UPRIGHT_KEEP_MS

        # 锁存量的是"已经确认摔了还没起来"，不是"当帧看起来像摔"。
        # 人摔在地上动不了的时候，帧与帧之间框会跳、分数会掉，没有锁存就会出现
        # "摔倒"两秒后又变回"正常"——这是最不能接受的失效方式。
        if moved and body_h and model_sig:
            fall_latched = True
            t_latch = now

        # ---------- 躺地锁存：补 BUG-043 的第二条通路 ----------
        # 实测最要命的失效：人真躺下了，pose 恰好丢人（n_person=0），
        # 于是 credible=False → moved=False → 整帧跳过，4 秒后自己降回"正常"，
        # 人还在屏幕前的地上躺着。这条通路不依赖 pose，也不依赖模型分：
        # **框连续横着（body_h 已内含 wh>=1.30）+ 上电后直立过**就够了。
        # 为什么要"上电后直立过"：老人本来就躺在床/沙发上时，上电第一帧
        # 框就是横的，没有这个前提会把"一直躺着"当成"刚摔倒"。
        #
        # BUG-051（2026-11-16 坐沙发误报）：原来这里写 (deg is None or deg>=45)，
        # 本意是"躯干角算不出来时宁可放过"，副作用却是"半身坐姿"这种假横框
        # 也被放行——半身坐沙发上，框扁（wh≈1.96）、躯干角算不出（deg=None）、
        # 模型分也不高（0.0），却一路顶成 suspected。真摔倒躺地上时虽然 pose
        # 也常丢人（deg=None），但模型分 fall_score 会高，能兜住。
        # 所以"横框可信"必须二选一：
        #   (A) 有可信躯干角 deg>=45（骨架证明真横着），或
        #   (B) 模型认 Fall（fall_score>=FALL_SCORE）
        # 两者都没有 → 就是"半身坐姿/凑近"的假横框 → 不算躺着。
        # 注意模型分门槛用 FALL_SCORE(0.35) 而不是 FALL_STRONG(0.50)：
        # 这里只是"横框值不值得信"的兜底，不是"确认摔倒"的终判——
        # 终判还有 model_sig 那道闸。用 0.50 会误伤 score 0.35~0.49 且
        # 躯干角恰好算不出来的真摔倒。
        lie_credible = (deg is not None and deg >= TRUNK_VETO_DEG) \
            or (fall_score >= FALL_SCORE)
        lie_ok = body_h and lie_credible and t_upright > 0
        # 滑窗而不是连续计数。为什么（2026-11-16 实测）：人躺在地上时 pose 会隔几帧
        # 丢一次人、框会跳一下，任何一帧不满足就清零，导致躺了 6 秒才锁上，
        # 那 6 秒里 HOLD_MS 一过状态就掉回 NORMAL，屏上写"正常"，人还在地上。
        # 用 6 帧窗口数命中数，允许漏 2 帧，但要求多数成立。
        lie_hist = ((lie_hist << 1) | (1 if lie_ok else 0)) & 0x3F
        lie_hits = 0
        t = lie_hist
        while t:
            lie_hits += t & 1
            t >>= 1
        if lie_ok and t_first_lie == 0:
            t_first_lie = now           # 这一段"横着"从此刻起算（确认延迟用）
        if lie_hist == 0:
            t_first_lie = 0             # 整个窗口都清了才重新计时
        if lie_hits >= LIE_WIN_HITS:
            if not fall_latched:
                print("[lie] 最近 %d 帧里 %d 帧横框（trunk=%s wh=%.2f），进入躺地锁存"
                      % (LIE_WIN, lie_hits,
                         ("%.0f" % deg) if deg is not None else "-", body_wh))
            fall_latched = True
            t_latch = now

        # "明显站着"的判据。为什么要单独画一条线：解除锁存时如果只用 body_u，
        # 一只竖着的手/半条腿也会让它成立——实测就发生过，人还躺着，告警被解除。
        # wh<=0.80 同时要求尺寸合格，半身进画面时 body_ok 通常不成立。
        up_ok = body_ok and body_wh <= UP_RELEASE_WH
        if fall_latched:
            if up_ok:
                up_cnt += 1
            else:
                up_cnt = 0
            if up_cnt >= UP_RELEASE_N:
                print("[lie] 连续 %d 帧明显竖着（wh=%.2f），解除躺地锁存"
                      % (up_cnt, body_wh))
                fall_latched = False        # 真站起来了
                lie_hist = 0
                up_cnt = 0
                t_first_lie = 0
                last_conf_ms = 0            # 这一跤结束了，下一次真摔必须能立刻报
                # BUG-059 配套：既然已经确认"站起来了"，降级就别再干等 HOLD_MS
                # 那 3 秒。把 t_sig 往回拨，下面的降级分支下一帧就生效，
                # 界面上"摔倒"到"正常"能立刻跟上人真实的动作。
                t_sig = now - HOLD_MS
            elif lie_ok:
                t_latch = now               # 横躺滑窗仍成立才算"还躺着"，续命
            elif now - t_latch > LATCH_MAX_MS:
                # 人站起来后 lie_ok 会变 False（框不横了），走到这里才轮到超时。
                # 之前用 body_h 续命：人站起来了但 falldown 偶尔给个扁框、body_h 仍真，
                # t_latch 被无限续命，60 秒超时永远够不着 → fall_latched 卡死、
                # state 卡在"摔倒"永不消失（复测截图的"摔倒 p=0.00"现场）。
                fall_latched = False        # 一分钟没看到横躺本人，别再挂着
                lie_hist = 0
                up_cnt = 0
                t_first_lie = 0
                last_conf_ms = 0            # 锁存超时解除，也当作这一跤结束
                t_sig = now - HOLD_MS       # 同上：锁存都解了，降级别再等
        else:
            up_cnt = 0

        stage = None
        want = -1
        blind = ""                      # "看不清"的原因码，空串表示这一帧看得清
        if fall_latched and body_h:
            # 锁存只证明"躺住了"，还不能证明"是摔的"：蹲下捡东西也能横两三帧，
            # 躺床上也会横着。所以升"确认"必须靠模型自己认（model_sig）——
            # 模型明确判 Fall 了，才敢端侧拍板 confirmed。
            # 只靠"横躺撑过了 LIE_CONFIRM_MS"（t_first_lie 超时）不升 confirmed：
            # 躺床上也是"先竖后横"且能撑很久，单凭时间熬不出来"是摔还是躺"。
            # 那种拿不准的，降级为 suspected，交给主机大模型看前后帧裁定
            # —— 这正是"端侧不漏、主机不误"的口径：端侧高召回（不漏报），
            #   把"是摔还是躺床"这种需要语义理解的判断留给主机，家属拍板。
            if model_sig:
                stage = "confirmed"
                want = ST_CONFIRM
            else:
                stage = "suspected"
                want = ST_SUSPECT
        elif moved and body_h and lie_credible:
            # 人是横的、之前也确实竖过，但模型不认——可能是被遮挡、可能是慢慢躺下。
            # 这种情况够不上报警，但足够值得家属看一眼，所以给"疑似"。
            # BUG-051：加 lie_credible 闸。半身坐姿的框也是"横的"（wh 虚高到 1.96），
            # 但它既没有可信躯干角、模型分也不高，本质是假横框，不能报疑似——
            # 否则家属看护场景里"坐沙发上休息"这种正常行为会反复被提醒。
            stage = "suspected"
            want = ST_SUSPECT
        else:
            # ---------- 判不了也得说话（stage=uncertain，只进列表、绝不报警）----------
            # 三种"人明明在画面里，但端侧拿不出结论"的形态：
            #   no_box     pose 找到人，falldown 一个框都没出 → 连形状都量不出来
            #   box_small  出了框但太小（人太远、或只进来半个身子）→ 尺寸下限过不去
            #   lying_no_history  框横着、尺寸也够，但躯干角算不出来（髋点被挡/没进画面）
            #                     且没见过他站起来 → 典型的"半身倒地"，上一版在这里完全静默
            # 这三种情况下端侧不给结论，但必须让主机知道"此处有人且我没看清"，
            # 否则家属永远不知道有人在画面里倒下了——报告里这叫"沉默性漏报"。
            if n_person >= 1:
                if best_box is None:
                    blind = "no_box"
                elif not body_ok:
                    blind = "box_small"
                elif body_h and not moved and deg is None:
                    blind = "lying_no_history"

            if blind:
                if t_blind == 0:
                    t_blind = now           # 这一段"看不清"从此刻起算
                cnt["unc"] += 1
                stage = "uncertain"
                # want 保持 -1：uncertain 不改对外状态机，屏上标签和 HBT 的 st 都不动。
                # 它只是"我看不清"这条事实的搬运工，不是判定结果。

        # 计时归零必须放在整条 if/elif/else 外面。放 else 分支里会留陈旧值：
        # 刚确认过摔倒、下一帧只是"看清了但正常"，t_blind 还挂着上一段的起点，
        # 再遇到一帧看不清就会立刻算成"已经连续看了 2.5 秒"，直接误报。
        if not blind:
            t_blind = 0

        # ---------- 实时状态机 ----------
        # 升级立刻生效：真摔了不能等下一轮。降级必须熬过 HOLD_MS：
        # 关键点会跳帧丢失，瞬时结论一抖就把"摔倒"抹掉，界面闪一下比不显示还糟。
        # now 上面判定那段已经取过了，这里不再重复取，免得两段时间戳不一致。
        # 锁存期间续命 state 的依据，必须是"明确横框"（lie_ok 滑窗仍成立），
        # 而不是"没框"（not body_h）。为什么：
        # 人真摔倒躺地上时，pose 隔几帧丢一次人、body_h 会掉、want 变 -1，此时
        # 若不续命 t_sig，HOLD_MS 一到 state 就逐级降回"正常"（BUG-043 原始现场）。
        #
        # BUG-059（2026-11-16 实测 ev1239 之后的连串事件）：上面这条原先是
        # `if fall_latched and lie_ok`，只有"当帧还看得出一条可信横框"才续命。
        # 可人真摔躺地上时，pose 会隔几帧丢一次人、falldown 的框也会闪，
        # lie_ok 一断 t_sig 就停止续命，HOLD_MS(3s) 一到 state 逐级降回 NORMAL——
        # 家属端实时画面写"正常"，人还躺在地上。这比不报警更危险：
        # 家属瞄一眼"正常"就不管了，等于系统主动把真事故抹掉。
        # 那为什么不怕 BUG-050（state 卡在"摔倒"永不降级）？因为解除锁存有两条
        # 明路，都由 fall_latched 自己把关：连续 N 帧明显竖着（真站起来了），
        # 或 LATCH_MAX_MS=60s 超时（一分钟没见着横躺的本人）。既然"人还躺着"
        # 这件事由锁存统一裁决，state 就不该绕开它自己抢跑降级。
        if fall_latched:
            t_sig = now

        st_changed = False
        if want >= 0 and want >= state:
            if want > state:
                state = want
                st_changed = True
            t_sig = now                     # 有强信号就一直续命
        elif state > ST_NORMAL and now - t_sig > HOLD_MS:
            state -= 1                      # 逐级降：摔倒 -> 疑似 -> 正常
            t_sig = now
            st_changed = True

        if model_sig:
            cnt["sig"] += 1
            if fall_box:
                try:
                    draw_fall(img, fall_box, fall_score)
                except Exception:
                    pass
        if state == ST_CONFIRM:
            cnt["conf"] += 1

        # 事件上报：状态跃迁才发，否则 suspected 会每 10 秒刷一条把告警表灌满。
        # confirmed 持续时每 30 秒补发一次心跳式提醒，其余情况静默。
        need_send = False
        if stage:
            if stage != last_evt_kind or blind != last_evt_why:
                # uncertain 多一道闸：必须"看不清"连续撑过 UNC_HOLD_MS。
                # 单帧找不到框（眨眼、转身、走过去）太常见，不熬这一刻就报，
                # 事件表里会全是噪音，主机的视觉复核也会被垃圾帧占满。
                if stage == "uncertain":
                    if t_blind and now - t_blind >= UNC_HOLD_MS:
                        need_send = True
                elif (stage == "confirmed" and last_conf_ms
                      and now - last_conf_ms < CONF_DUP_MS):
                    # 同一跤的重报闸口。走到这条分支说明 last_evt_kind 已经被清空过
                    # （中间人丢了、stage 空了超过 QUIET_RESET_MS），但人其实还在地上躺着。
                    # 此时 stage 由空重新变 confirmed，看着像"新事件"，其实还是同一个跤。
                    need_send = False
                else:
                    need_send = True
            elif stage == "confirmed" and now - last_evt_ms > EVT_REPEAT_MS:
                need_send = True
            elif (stage == "uncertain" and blind != "lying_no_history"
                  and now - last_evt_ms > UNC_REPEAT_MS):
                # "看不见人/人太小"是持续状态，隔一分钟补一次，别让它断线；
                # lying_no_history 反过来——整夜躺床上会一直横着，周期补报会刷几百条。
                need_send = True
        if need_send:
            ev = {
                "seq": seq,
                "dev": "k230d",
                "ts": now,
                "type": "fall",
                "stage": stage,
                "score": round(float(fall_score), 3),
                # 谁摔的。unknown 时后端不该硬绑身份——宁可显示"未识别"，
                # 也不能把爷爷的跌倒记到奶奶头上。
                "who": last_who,
                "whosc": round(float(last_who_sc), 3),
                # crd=0 表示"端侧自己也没把握"，why 写清是哪种看不清。
                # 后端只把 crd=0 当线索，绝不当结论——L0 只入库，不惊动人。
                "crd": 0 if blind else 1,
                "why": blind,
                "ev": {
                    "p_fall": round(float(fall_score), 3),
                    "trunk_deg": round(float(deg), 1) if deg is not None else -1,
                    "head_below_hip": 1 if (deg is not None and deg >= 75) else 0,
                    "leg_ext": 0,
                    "frames": FALL_EVERY,
                    "n_person": n_person,
                    "body_wh": round(float(body_wh), 2),
                    # 时序跃迁证据（"两者结合"裁决用）：这条 confirmed/suspected
                    # 是不是建立在「上电后确实直立过 → 现在横躺」的跃迁上。
                    # 1 = 先竖后横（真摔/躺沙发都这样，区别于"本来就在横的状态"）；
                    # 0 = 上电至今没见直立过（老人可能一直躺着，不能当"刚摔"）。
                    # upright_ago_ms = 最近一次直立距今多久，主机据此判断时序新旧：
                    # 越小越像"刚摔"（直立是刚刚的事），越大越像"躺了一阵"。
                    "fell_from_upright": 1 if t_upright > 0 else 0,
                    "upright_ago_ms": (now - t_upright) if t_upright > 0 else -1,
                },
                "track": 1,
            }
            if fall_box:
                ev["bbox"] = [int(fall_box[0]), int(fall_box[1]),
                              int(fall_box[2]), int(fall_box[3])]
            elif best_box:
                # 没出 Fall 框但有人体框时也要带 bbox：后端/主机的裁图、
                # 环形缓冲取帧都靠它定位，缺了就只能送整幅图，画面里人可能很小。
                ev["bbox"] = [int(best_box[0]), int(best_box[1]),
                              int(best_box[2]), int(best_box[3])]
            try:
                line = "EVT " + ujson.dumps(ev) + "\n"
                write_all(uart, line.encode())
            except Exception as e:
                print("!! EVT:", e)
            last_evt_ms = now
            last_evt_kind = stage
            last_evt_why = blind
            t_quiet = 0                     # 刚报过，静默计时重来
            if stage == "confirmed":
                last_conf_ms = now
            # 每发一条事件就重开一个推流窗口。为什么必须在这重置：
            # STRM_BURST_MS 是"事件期间最多连推 90 秒"的闸，但它只在
            # stage 由 None 变非 None 时起算。假设先是一段很长的 uncertain
            # （老人躺床上没动、或者半身），窗口 90 秒就烧完了；这时如果
            # 真的摔下来，stage 一直是非 None，ev_active 不跳变，窗口不会重置
            # ——新事件一帧都推不出去，家属点开告警只会看到空回放。
            # 事件是这条链路上最贵的一件事，它必须自带取帧窗口。
            t_strm_start = now
            if blind:
                print("[EVT] uncertain why=%s pose=%d wh=%.2f trunk=%s (b%d)"
                      % (blind, n_person, body_wh,
                         ("%.0f" % deg) if deg is not None else "-", frames))
            else:
                print("[EVT] %s score=%.2f trunk=%s face=%d who=%s(%.2f)"
                      % (stage, fall_score, ("%.0f" % deg) if deg is not None else "-",
                         face_n, last_who, last_who_sc))
        elif not stage:
            # 静默够久才抹掉"上次报过什么"。原来是无条件立刻清，撞上躺地后
            # pose 成片丢人（实测 39 条采样 34 条 per=0）就会连环重报：
            # 丢人的那几帧 stage 为空 → 记录被抹 → 下一帧重新 confirmed → 又发一条。
            if t_quiet == 0:
                t_quiet = now
            elif now - t_quiet > QUIET_RESET_MS:
                last_evt_kind = ""
                last_evt_why = ""
        else:
            t_quiet = 0

        # ---------- 状态变了就要说 ----------
        # 每帧都在 FRM 里推图，但图里没有"结论"这层信息（板端叠字只能画英文、
        # 还可能没有字库）。结论走 HBT 这条控制通道，后端读到立刻就能渲染。
        # 这里不等 HBT_EVERY 周期，跃迁当帧就补一条——延迟从 7 秒降到 0.25 秒。
        if st_changed:
            emit_hbt()
            print("[st] -> %d" % state)

        # 画面左上角叠一行字，让存证图自己带结论
        draw_state_text(img, state, blind)

        # ---------- 上屏 ----------
        # 必须在 sensor.run() 之后调（本函数前面已保证）。显示出错只吞掉，
        # 绝不能让一块屏把推流和判定一起拖死。
        if disp_ok:
            try:
                Display.show_image(img, 0, (DISP_H - H) // 2)
            except Exception:
                pass

        # ---------- 推流：按需，不再常开 ----------
        # 单帧 JPEG 编码 36 ms + UART 发送 150~160 ms，是端侧最贵的一笔开销
        # （占到单帧耗时的四成以上）。没人看的时候推出去纯属白烧。
        # 只在两种情况下推：
        #   1) 家属正在看实时画面 —— 主机下发 LIVE1
        #   2) 事件期间（疑似 / 确认 / 看不清）—— 不推的话主机环形缓冲是空的，
        #      家属点开告警根本没有帧可回放
        # 副作用是好事：正常状态不入缓冲，回放天然只剩"疑似→跌倒"这一段，
        # 不会被几分钟的正常画面灌满（这正是需求里要的"正常不用保存"）。
        # 事件期间推流要有上限：老人整夜躺在床上一动不动，端侧会一直处于
        # uncertain/confirmed，若不封顶就是"没人看也在推"，跟按需推流的初衷相反。
        # 前 90 秒足够覆盖"摔倒当下"这段回放，再往后家属想看就点开实时画面。
        ev_active = stage is not None
        if ev_active and not t_strm_start:
            t_strm_start = now
        elif not ev_active:
            t_strm_start = 0
        send_frm = stream_live or (ev_active
                                  and (now - t_strm_start) <= STRM_BURST_MS)
        if send_frm:
            jpg = img.compress(quality=QUALITY)
            # seq 只在真正发帧时递增。它唯一的用处是让主机检测"序号跳变 = 丢帧"，
            # 如果按帧计数递增，跳过不发的那几帧会被记成丢包，日志里全是假 gaps。
            hdr = "FRM %d %d\n" % (seq, len(jpg))
            write_all(uart, hdr.encode())
            write_all(uart, jpg)
            seq += 1

        frames += 1
        cnt["win_n"] += 1

        if MAX_FRAMES and frames >= MAX_FRAMES:
            el = time.ticks_ms() - t_start
            print("[done] 到达帧上限 %d，平均 %.2f fps，状态=%d"
                  % (MAX_FRAMES, frames * 1000.0 / el if el > 0 else 0, state))
            break

        if frames % HBT_EVERY == 0:
            emit_hbt()

        # 每帧必收：三模型同驻，隔帧回收会把内存顶爆（实测 30 帧一次第 7 帧卡死）
        gc.collect()

        # 串口数据已经在循环开头统一读掉了（顺带处理 RST），这里不再重复读。


def _run():
    """带清理的入口。单独抽出来是为了让 launcher 也能复用清理逻辑：

        import ai_mix
        ai_mix.MAX_FRAMES = 150      # 跑 150 帧自动收工
        ai_mix._run()

    直接 exec 整个文件时走底部 __main__ 分支，行为完全一样。
    """
    try:
        main()
    except KeyboardInterrupt:
        print("[stop] 用户中断")
    except Exception as e:
        print("[FATAL] %s: %s" % (type(e).__name__, e))
    finally:
        # sensor 是 main() 的局部变量，模块级拿不到——之前这里一直静默 NameError，
        # 等于从来没真正 stop 过。收工后不释放，下次再跑就是 "already inited"。
        try:
            _UART.deinit()
        except Exception as e:
            print("[cleanup] uart.deinit: %s" % e)
        try:
            _SENSOR.stop()
        except Exception as e:
            print("[cleanup] sensor.stop: %s" % e)
        try:
            Display.deinit()
        except Exception:
            pass
        try:
            MediaManager.deinit()
        except Exception:
            pass
        print("[done]")


if __name__ == "__main__":
    _run()
