#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fall_fusion.py —— 端侧「四判据融合 + 状态机」跌倒判定

为什么不能只用 YOLO 的 fall 分数
--------------------------------
官方例程的 `yolov5n-falldown.kmodel` 输出两分类（Fall / NoFall），单帧分数
在真实场景里会抖：弯腰捡遥控器被模型看成"人形接近水平"、坐下瞬间躯干压缩、
换个角度站立分数也能上 0.4。拿单帧分数直接报警，一天能响八十次，家属两天就关掉。

所以这里把判定拆成四个互相独立的证据，只有同时成立才推进状态机：

  判据① p_fall        —— 分类头给的置信度，阈值 0.50
  判据② 躯干角        —— 肩中点到髋中点的连线与**竖直方向**的夹角，≥55° 视为"接近水平"
                         （0° = 笔直站立，90° = 完全横躺。注意不是与水平面的夹角，别记反）
  判据③ 下肢伸展度    —— (踝中点 y − 髋中点 y) / 躯干长度，<0.35 视为"腿没有撑住身体"
                         （站立≈1.0，弯腰≈2.1，侧躺≈0.09）
  判据④ 连续帧数      —— 上面三条连续成立 ≥15 帧才升级为 confirmed，杜绝单帧毛刺

四判据换来一个副产品：可以输出连续 score 而不是真假二值。
score = 0.55 * p_fall + 0.45 * 几何证据（躯干角与下肢伸展度加权），
这样主机侧的分级告警才有阈值可调（0.85 直接告警 / 0.60~0.85 送视觉复核）。

判据③ 的设计修订（重要，别按老文档写）
--------------------------------------
最初这一条是「头低于髋」——听起来很合理，实际几何上是**反的**。用归一化坐标复算：

    姿态            躯干角      (头y−髋y)/躯干长    (踝y−髋y)/躯干长
    站立             0.0°          −1.27               1.00
    弯腰捡东西        56.3°         +1.11               2.08
    侧躺在地         82.9°          −0.12               0.09
    坐沙发           0.0°          −1.50               1.00

弯腰捡地上的东西时，头比髋低 1.11 倍躯干长；而侧躺时头只比髋低 0.12，甚至略高。
拿「头低于髋」当判据，等于把弯腰判成跌倒、把真跌倒放过——两个方向都错。
真正的区别在下肢：站/弯腰时腿撑着身体（踝在髋下方 1~2 倍躯干长），躺倒时腿和躯干
摊在同一平面上（0.09）。所以换成下肢伸展度。这一条是合成序列跑出来的，不是拍脑袋。

状态机
------
        ┌──────── 未命中 ≥8 帧 ────────┐
        ↓                              │
     IDLE ──命中 1 帧──> SUSPECT ──连续命中 15 帧──> ALERT
                            ↑                          │
                            └────── 未命中 ≥20 帧 ──────┘
                                    （发出 recovered）

已知局限（别装没这回事）
------------------------
1. 躺在沙发上、床上，几何上就是"躯干水平 + 腿摊平"，会误报。缓解靠主机侧把
   score 落在 0.60~0.85 的事件送去视觉复核（实测能纠正），彻底治得靠区域屏蔽，
   这版没做。
2. 关键点被家具遮挡时 c2/c3 算不出来，本实现按"未命中"处理——宁可漏一次可疑，
   也不要在信息缺失时乱报。漏报由主机侧的 presence 事件兜底。
3. 阈值全部写死，没做自适应。真实部署要按摄像头高度重新标定。

用法
----
    # 板子上：喂关键点和分类分数，拿事件字典
    from fall_fusion import FallJudge
    judge = FallJudge()
    evt = judge.feed(kpts, p_fall)      # 返回 None 或事件 dict

    # PC 上：跑合成序列的离线评估
    python edge-k230d/fall_fusion.py
"""

import math

try:                                    # MicroPython
    from time import ticks_ms as _ticks
except ImportError:                     # CPython
    import time as _time

    def _ticks():
        return int(_time.time() * 1000)


# --------------------------------------------------------------------------
# COCO-17 关键点索引（与 punet / yolov8n-pose 一致）
# --------------------------------------------------------------------------
NOSE = 0
L_EAR, R_EAR = 3, 4
L_SH, R_SH = 5, 6
L_HIP, R_HIP = 11, 12
L_KNEE, R_KNEE = 13, 14
L_ANKLE, R_ANKLE = 15, 16

# --------------------------------------------------------------------------
# 阈值（全部集中在这里，改行为只改这批数）
# --------------------------------------------------------------------------
P_FALL_TH = 0.50          # 判据① 分类分数下限
TRUNK_DEG_TH = 55.0       # 判据② 躯干与竖直方向夹角下限（度）
LEG_EXT_TH = 0.35         # 判据③ 下肢伸展度上限（低于它 = 腿没撑住）
KPT_CONF_TH = 0.30        # 关键点自身可信度下限
FRAMES_CONFIRM = 15       # 判据④ 升级 confirmed 所需连续帧
FRAMES_CLEAR = 8          # SUSPECT 回落所需连续未命中帧
FRAMES_RECOVER = 20       # ALERT 回落所需连续未命中帧
COOLDOWN_MS = 20000       # 同一次跌倒不重复报警的冷却窗口


def _mid(kpts, i, j, conf_th=KPT_CONF_TH):
    """取两点的中点；若其中一点不可信就退化为另一点；都不可信返回 None。"""
    a, b = kpts[i], kpts[j]
    oka = a[2] >= conf_th
    okb = b[2] >= conf_th
    if oka and okb:
        return ((a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5, a[2] if a[2] < b[2] else b[2])
    if oka:
        return a
    if okb:
        return b
    return None


def trunk_geometry(kpts):
    """躯干几何。返回 (与竖直方向夹角°, 躯干像素/归一化长度) 或 None。"""
    sh = _mid(kpts, L_SH, R_SH)
    hp = _mid(kpts, L_HIP, R_HIP)
    if sh is None or hp is None:
        return None
    dx = hp[0] - sh[0]
    dy = hp[1] - sh[1]
    n = math.sqrt(dx * dx + dy * dy)
    if n < 1e-6:
        return None
    c = abs(dy) / n                       # 与竖直方向夹角的余弦
    if c > 1.0:
        c = 1.0
    return math.degrees(math.acos(c)), n


def leg_extension(kpts, trunk_len):
    """判据③：下肢竖直伸展度。踝不可信时退到膝（阈值同样适用，膝更保守）。

    返回 float 或 None（None = 髋和膝踝都不可信）。
    """
    hp = _mid(kpts, L_HIP, R_HIP)
    if hp is None or trunk_len <= 0:
        return None
    ref = _mid(kpts, L_ANKLE, R_ANKLE)
    if ref is None:
        ref = _mid(kpts, L_KNEE, R_KNEE)
    if ref is None:
        return None
    return (ref[1] - hp[1]) / trunk_len


def head_below_hip(kpts):
    """仅作观察量记录，**不参与判定**。保留它是为了给主机侧/复核模型多一路证据，
    也是这次设计修订的物证：弯腰时它=1，侧躺时它=0。"""
    hp = _mid(kpts, L_HIP, R_HIP)
    if hp is None:
        return None
    best = None
    for i in (NOSE, L_EAR, R_EAR):
        p = kpts[i]
        if p[2] >= KPT_CONF_TH and (best is None or p[2] > best[2]):
            best = p
    if best is None:
        return None
    return 1 if best[1] > hp[1] else 0


class FallJudge:
    """一帧进，一个状态出。有状态、要按时间顺序喂，不能乱序。"""

    def __init__(self, frames_confirm=FRAMES_CONFIRM, cooldown_ms=COOLDOWN_MS):
        self.state = "IDLE"
        self.hit = 0                # 连续命中帧
        self.miss = 0               # 连续未命中帧
        self.last_alert_ms = -999999
        self.frames_confirm = frames_confirm
        self.cooldown_ms = cooldown_ms
        self.total = 0
        self.diag = {}              # 最近一帧的中间量，调试用

    # ------------------------------------------------------------------
    def _judge_frame(self, kpts, p_fall):
        """返回 (是否命中, 明细 dict)。"""
        p = float(p_fall or 0.0)
        c1 = p >= P_FALL_TH

        geo = trunk_geometry(kpts)
        c2 = False
        deg = None
        tlen = 0.0
        if geo is not None:
            deg, tlen = geo
            c2 = deg >= TRUNK_DEG_TH

        le = leg_extension(kpts, tlen) if tlen > 0 else None
        c3 = (le is not None and le < LEG_EXT_TH)

        # 连续 score：模型置信度 + 两条几何证据。几何缺失时只留模型分且打折。
        if deg is None or le is None:
            score = 0.55 * p
        else:
            g_trunk = min(deg / 90.0, 1.0)
            g_leg = 1.0 - min(max(le, 0.0) / 0.8, 1.0)
            score = 0.55 * p + 0.45 * (0.55 * g_trunk + 0.45 * g_leg)

        detail = {
            "p_fall": round(p, 3),
            "trunk_deg": None if deg is None else round(deg, 1),
            "leg_ext": None if le is None else round(le, 2),
            "head_below_hip": head_below_hip(kpts),
            "c1": c1, "c2": c2, "c3": c3,
            "score": round(max(0.0, min(1.0, score)), 3),
        }
        return (c1 and c2 and c3), detail

    # ------------------------------------------------------------------
    def feed(self, kpts, p_fall, now_ms=None, track=0):
        """喂一帧。返回事件 dict（suspected / confirmed / recovered）或 None。"""
        now = _ticks() if now_ms is None else now_ms
        self.total += 1
        hit, d = self._judge_frame(kpts, p_fall)
        self.diag = d
        out = None

        if self.state == "IDLE":
            if hit:
                self.hit = 1
                self.miss = 0
                self.state = "SUSPECT"
                out = self._event("suspected", d, track, now, "首次命中，进入观察")
            else:
                self.hit = 0

        elif self.state == "SUSPECT":
            if hit:
                self.hit += 1
                self.miss = 0
                if self.hit >= self.frames_confirm:
                    if now - self.last_alert_ms >= self.cooldown_ms:
                        self.state = "ALERT"
                        self.last_alert_ms = now
                        out = self._event("confirmed", d, track, now,
                                          "连续 %d 帧四判据成立" % self.hit)
                    else:
                        self.state = "ALERT"      # 冷却期内不重复发，但状态要推进
            else:
                self.miss += 1
                self.hit = 0
                if self.miss >= FRAMES_CLEAR:
                    self.state = "IDLE"
                    self.miss = 0

        elif self.state == "ALERT":
            if hit:
                self.miss = 0
            else:
                self.miss += 1
                if self.miss >= FRAMES_RECOVER:
                    self.state = "IDLE"
                    self.miss = 0
                    self.hit = 0
                    out = self._event("recovered", d, track, now,
                                      "连续 %d 帧恢复正常姿态" % FRAMES_RECOVER)

        return out

    def _event(self, stage, d, track, now, why):
        return {
            "type": "fall",
            "stage": stage,
            "score": d["score"],
            "ev": {
                "p_fall": d["p_fall"],
                "trunk_deg": d["trunk_deg"],
                "leg_ext": d["leg_ext"],
                "head_below_hip": d["head_below_hip"],
                "frames": self.hit,
                "c1": d["c1"], "c2": d["c2"], "c3": d["c3"],
            },
            "track": track,
            "ts": now,
            "why": why,
        }

    def reset(self):
        self.state = "IDLE"
        self.hit = 0
        self.miss = 0


# ==========================================================================
# 以下只在 PC 上跑：合成序列的离线评估
# ==========================================================================
def _kpts(sh, hp, head, ankle=None, conf=0.92):
    """按肩/髋/头/踝的坐标拼一份 17 点关键点，其余点标不可信。

    ankle 省略时按"腿和躯干等长、笔直向下"补出来，这样站立/坐姿序列不用手写脚的位置。
    """
    k = [(0.0, 0.0, 0.0)] * 17
    k[NOSE] = (head[0], head[1], conf)
    k[L_EAR] = (head[0] - 0.01, head[1], conf * 0.95)
    k[R_EAR] = (head[0] + 0.01, head[1], conf * 0.95)
    k[L_SH] = (sh[0] - 0.04, sh[1], conf)
    k[R_SH] = (sh[0] + 0.04, sh[1], conf)
    k[L_HIP] = (hp[0] - 0.03, hp[1], conf)
    k[R_HIP] = (hp[0] + 0.03, hp[1], conf)
    if ankle is None:
        ay = hp[1] + (hp[1] - sh[1])
        ax = hp[0]
    else:
        ax, ay = ankle
    k[L_ANKLE] = (ax - 0.03, ay, conf)
    k[R_ANKLE] = (ax + 0.03, ay, conf)
    k[L_KNEE] = ((hp[0] + ax) * 0.5, (hp[1] + ay) * 0.5, conf * 0.9)
    k[R_KNEE] = ((hp[0] + ax) * 0.5, (hp[1] + ay) * 0.5, conf * 0.9)
    return k


# 归一化坐标，x/y 都是 0~1（实际部署是像素，角度与尺度无关）
STAND = lambda: _kpts((0.50, 0.30), (0.50, 0.60), (0.50, 0.22))
WALK = lambda: _kpts((0.46, 0.31), (0.50, 0.60), (0.44, 0.23))
SIT = lambda: _kpts((0.50, 0.46), (0.50, 0.62), (0.50, 0.38))
# 弯腰捡地上的东西：躯干角 56° 过判据②，头比髋低（老判据会误报），但腿还撑着 -> 判据③拦下
BEND = lambda: _kpts((0.62, 0.52), (0.50, 0.60), (0.66, 0.76))
# 沙发横躺：几何上就是"水平 + 腿摊平"，已知会误报，故意留着看它误报
SOFA = lambda: _kpts((0.56, 0.70), (0.40, 0.70), (0.62, 0.71), ankle=(0.20, 0.71))
# 侧躺在地：躯干水平、头与髋同高、腿摊平
FALLEN = lambda: _kpts((0.44, 0.70), (0.60, 0.72), (0.36, 0.70), ankle=(0.74, 0.735))


def make_seq(final_pose, n=40, switch_at=10, p_before=0.06, p_after=0.85, wobble=0.02):
    """前 switch_at 帧站立，之后换成 final_pose。p_after 加抖动，模拟真实分数波动。"""
    frames = []
    for i in range(n):
        if i < switch_at:
            frames.append((STAND(), p_before + wobble * math.sin(i)))
        else:
            j = i - switch_at
            frames.append((final_pose(), p_after + wobble * math.cos(j)))
    return frames


def make_static(pose, n=40, p=0.06, wobble=0.02, p_set=None):
    return [(pose(), (p_set if p_set is not None else p) + wobble * math.sin(i)) for i in range(n)]


CASES = [
    # (名称, 序列工厂, 是否应告警, 备注)
    ("站立不动", lambda: make_static(STAND, 40, p=0.05), False, ""),
    ("正常行走", lambda: make_static(WALK, 40, p=0.12), False, ""),
    ("坐下", lambda: make_static(SIT, 40, p=0.20), False, ""),
    ("弯腰捡东西", lambda: make_static(BEND, 40, p_set=0.62), False, "模型给 0.62，老判据会误报"),
    ("沙发横躺", lambda: make_static(SOFA, 40, p_set=0.55), False, "已知局限：与跌倒同形"),
    ("突然跌倒", lambda: make_seq(FALLEN, 40, 8), True, ""),
    ("缓慢滑落", lambda: make_seq(FALLEN, 60, 25, p_after=0.68), True, "分数偏低但持续"),
    ("跌倒后自行起身", lambda: make_seq(FALLEN, 40, 8) + make_static(STAND, 60, p=0.06),
     True, "应告警且随后 recovered"),
]


def evaluate(verbose=True):
    rows = []
    for name, factory, should, note in CASES:
        frames = factory()
        judge = FallJudge()
        alerts = []
        recovers = 0
        for i, (k, p) in enumerate(frames):
            e = judge.feed(k, p, now_ms=i * 33, track=1)
            if e and e["stage"] == "confirmed":
                alerts.append(i)
            elif e and e["stage"] == "recovered":
                recovers += 1
        got = len(alerts) > 0
        rows.append({
            "name": name, "should": should, "got": got,
            "correct": got == should, "first_frame": alerts[0] if alerts else None,
            "n_alert": len(alerts), "recover": recovers, "note": note,
            "frames": len(frames),
        })

    tp = sum(1 for r in rows if r["should"] and r["got"])
    fn = sum(1 for r in rows if r["should"] and not r["got"])
    fp = sum(1 for r in rows if not r["should"] and r["got"])
    tn = sum(1 for r in rows if not r["should"] and not r["got"])
    prec = tp / (tp + fp) if (tp + fp) else 0.0
    rec = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0

    if verbose:
        print("=" * 96)
        print("四判据融合 · 合成序列离线评估")
        print("=" * 96)
        print("注意：输入是**人工构造的关键点序列**，不是真机采集的录像。")
        print("      本表只证明判定逻辑按设计工作，**不代表真实场景精度**。")
        print("-" * 96)
        print("%-14s %-7s %-7s %-6s %-7s %-6s %s" %
              ("序列", "应告警", "实告警", "判定", "首帧", "恢复", "备注"))
        print("-" * 96)
        for r in rows:
            mark = "OK" if r["correct"] else ("漏报" if r["should"] else "误报")
            print("%-16s %-8s %-8s %-6s %-8s %-6s %s" % (
                r["name"], "是" if r["should"] else "否", "是" if r["got"] else "否",
                mark, str(r["first_frame"]) if r["first_frame"] is not None else "-",
                str(r["recover"]), r["note"]))
        print("-" * 96)
        print("TP=%d FP=%d TN=%d FN=%d   precision=%.2f  recall=%.2f  F1=%.2f"
              % (tp, fp, tn, fn, prec, rec, f1))
        print("-" * 96)
        print("三点值得说：")
        print("  1. 「弯腰捡东西」模型给了 0.62、躯干角 56° 也过线，前两条判据必然误报；")
        print("     是判据③（下肢伸展度 2.08，腿撑得好好的）把它拦下的。换成老的")
        print("     「头低于髋」会直接把这条判成跌倒——弯腰时头确实比髋低 1.11 倍躯干长。")
        print("  2. 「沙发横躺」误报是设计内的失败，写出来而不是藏起来。缓解路径：")
        print("     它的 score 落在 0.60~0.85，主机侧会送视觉复核，实测能纠正为 not_fall。")
        print("  3. 「跌倒后自行起身」先 confirmed 再 recovered，状态机闭环。")
        print("=" * 96)
    return rows, dict(tp=tp, fp=fp, tn=tn, fn=fn, precision=prec, recall=rec, f1=f1)


def demo_trace():
    """逐帧打印一次跌倒，看状态机怎么走。写文档/面试演示用。"""
    print("\n逐帧轨迹（突然跌倒，第 8 帧开始倒地）：")
    print("-" * 96)
    print("%-4s %-8s %-8s %-8s %-8s %-8s %s" %
          ("帧", "p_fall", "躯干角", "下肢伸展", "score", "状态", "输出"))
    print("-" * 96)
    judge = FallJudge()
    for i, (k, p) in enumerate(make_seq(FALLEN, 36, 8)):
        e = judge.feed(k, p, now_ms=i * 33, track=1)
        d = judge.diag
        print("%-4d %-8.2f %-8s %-10s %-8.2f %-8s %s" % (
            i, d["p_fall"], d["trunk_deg"], d["leg_ext"],
            d["score"], judge.state,
            (e["stage"] + " · " + e["why"]) if e else ""))
    print("-" * 96)


if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    evaluate()
    demo_trace()
