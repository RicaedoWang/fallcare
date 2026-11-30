# -*- coding: utf-8 -*-
"""
姿态测试监控器 —— 给"站立 / 蹲下 / 躺地"三个测试案例留证据。

为什么要有这东西：
    端侧每帧都在算 trunk(躯干角) / wh(框宽高比) / unc(看不清原因码)，
    但这些数只活在板子内存里。人眼盯着屏看，只能看出"标签变没变"，
    看不出"为什么变、什么时候变、变之前那一秒是什么数"。
    汇报时被人问一句"你怎么知道是躯干角否决起作用"，没有台账就答不上来。

它干四件事（互相独立，少一件都缺证据）：
    1. 高频采样 /api/health 里的 posture，落 CSV —— 这是"数值曲线"
    2. 盯 /api/events 新事件，出现即打印 —— 这是"判定结果"
    3. 每隔 N 秒抓一帧 /api/camera/latest.jpg —— 这是"当时画面长什么样"
    4. 热标记：轮询一个标记文件，里面写啥就记进 CSV 的 scenario 列
       —— 让"第几秒换的场景"这件事有时间戳，不用靠我猜

用法：
    python tools/posture_watch.py --dur 100 --hz 2 --snap 2

    另开一处，随时改 logs/_scenario.txt 打标记，例如：
        echo "S1-stand"      > logs/_scenario.txt
        echo "S2-squat"      > logs/_scenario.txt
        echo "S3-lying"      > logs/_scenario.txt
        echo "END"           > logs/_scenario.txt

输出：
    logs/watch_<时间戳>.csv     全量采样
    logs/watch_<时间戳>.events  jsonl，每个新事件一行
    logs/watch_<时间戳>/*.jpg   抓帧
    stdout                      精简摘要（每 2 秒一行 + 事件即时一行）
"""
import argparse
import csv
import json
import os
import sys
import time
import urllib.request

# 中文 Windows 控制台默认 GBK，重定向到文件时更会乱码，这里直接钉死 UTF-8
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _get(url, timeout=3.0, binary=False):
    req = urllib.request.Request(url, headers={"Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    return data if binary else json.loads(data.decode("utf-8", "replace"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8787")
    ap.add_argument("--dur", type=float, default=100.0, help="总时长（秒）")
    ap.add_argument("--hz", type=float, default=2.0, help="采样频率（每秒几次）")
    ap.add_argument("--snap", type=float, default=2.0, help="抓帧间隔（秒），0=不抓")
    ap.add_argument("--mark-file", default=os.path.join(ROOT, "logs", "_scenario.txt"))
    ap.add_argument("--outdir", default=os.path.join(ROOT, "logs"))
    args = ap.parse_args()

    os.makedirs(args.outdir, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    csv_path = os.path.join(args.outdir, "watch_%s.csv" % stamp)
    evt_path = os.path.join(args.outdir, "watch_%s.events" % stamp)
    shot_dir = os.path.join(args.outdir, "watch_%s" % stamp)
    if args.snap > 0:
        os.makedirs(shot_dir, exist_ok=True)

    # 标记文件先清空，避免上一轮的旧标记混进来
    try:
        with open(args.mark_file, "w", encoding="utf-8") as f:
            f.write("")
    except Exception as e:
        print("!! 标记文件初始化失败（不影响采样）:", e)

    cols = ["mono_s", "scenario", "st", "code", "text", "trunk", "wh",
            "persons", "faces", "unc", "unc_n", "fps", "seq", "thumb"]
    f_csv = open(csv_path, "w", encoding="utf-8", newline="")
    w = csv.writer(f_csv)
    w.writerow(cols)

    f_evt = open(evt_path, "w", encoding="utf-8")

    print("=" * 74)
    print("姿态监控开始  时长 %.0fs  采样 %.1f Hz  抓帧 %.1fs" % (args.dur, args.hz, args.snap))
    print("  CSV   :", csv_path)
    print("  事件  :", evt_path)
    if args.snap > 0:
        print("  抓帧  :", shot_dir)
    print("  标记  :", args.mark_file)
    print("=" * 74)

    t0 = time.time()
    period = 1.0 / max(args.hz, 0.2)
    last_snap = 0.0
    last_print = 0.0
    shot_n = 0
    last_evt_id = None
    last_scen = ""
    n = 0
    err_streak = 0

    try:
        while True:
            mono = time.time() - t0
            if mono > args.dur:
                break

            # ---- 热标记：文件内容变了就认新场景 ----
            scen = last_scen
            try:
                with open(args.mark_file, "r", encoding="utf-8") as f:
                    txt = f.read().strip()
                if txt and txt != last_scen:
                    scen = txt
                    last_scen = txt
                    print(">>> [%6.1fs] 标记切换 -> %s" % (mono, scen))
                    f_evt.write(json.dumps({"mono_s": round(mono, 2), "mark": scen},
                                           ensure_ascii=False) + "\n")
                    f_evt.flush()
            except FileNotFoundError:
                pass
            except Exception:
                pass

            # ---- 采样 ----
            st = code = text = unc = ""
            trunk = wh = -1
            persons = faces = unc_n = seq = 0
            fps = 0.0
            thumb = ""
            try:
                h = _get(args.base + "/api/health")
                # 注意：/api/health 里相机是挂在 serial 下面的（serial.camera），
                # 不是顶层。早期版本这里取 h["camera"] 恒为空，采了一整屏 -1。
                cam = h.get("camera") or (h.get("serial") or {}).get("camera") or {}
                po = cam.get("posture") or {}
                st = po.get("st", "")
                code = po.get("code", "")
                text = po.get("text", "")
                trunk = po.get("trunk", -1)
                wh = po.get("wh", 0)
                persons = po.get("persons", 0)
                faces = po.get("faces", 0)
                unc = po.get("unc", "") or ""
                unc_n = po.get("unc_n", 0)
                seq = po.get("seq", 0)
                fps = round(float(cam.get("fps", 0.0)), 2)
                err_streak = 0
            except Exception as e:
                err_streak += 1
                if err_streak in (1, 10, 50):
                    print("!! 采样失败 x%d: %s" % (err_streak, e))

            # ---- 新事件 ----
            try:
                evs = _get(args.base + "/api/events?limit=4")
                if isinstance(evs, dict):
                    evs = evs.get("items") or evs.get("events") or []
                for e in evs:
                    eid = e.get("id")
                    if eid is None:
                        continue
                    if last_evt_id is None:
                        last_evt_id = eid
                        continue
                    if eid <= last_evt_id:
                        continue
                    last_evt_id = eid
                    rec = {
                        "mono_s": round(mono, 2),
                        "scenario": scen,
                        "id": eid,
                        "stage": e.get("stage"),
                        "why": (e.get("ev") or {}).get("why", ""),
                        "trunk": e.get("trunk_deg"),
                        "wh": (e.get("ev") or {}).get("body_wh"),
                        "p_fall": e.get("p_fall"),
                        "frames_n": e.get("frames_n"),
                        "thumb": e.get("thumb_path"),
                    }
                    f_evt.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    f_evt.flush()
                    print(">>> [%6.1fs] %s [EVT#%d] stage=%-10s trunk=%-5s wh=%-5s p_fall=%s frames=%s"
                          % (mono, scen or "-", eid, e.get("stage"),
                             e.get("trunk_deg"), (e.get("ev") or {}).get("body_wh"),
                             e.get("p_fall"), e.get("frames_n")))
            except Exception:
                pass

            # ---- 抓帧 ----
            if args.snap > 0 and mono - last_snap >= args.snap:
                last_snap = mono
                shot_n += 1
                fn = os.path.join(shot_dir, "t%05.1f_%s.jpg" % (mono, scen or "x"))
                thumb = os.path.basename(fn)
                try:
                    jpg = _get(args.base + "/api/camera/latest.jpg", timeout=4.0, binary=True)
                    with open(fn, "wb") as f:
                        f.write(jpg)
                except Exception:
                    thumb = ""

            w.writerow([round(mono, 2), scen, st, code, text, trunk, wh,
                        persons, faces, unc, unc_n, fps, seq, thumb])
            n += 1
            if n % 5 == 0:
                f_csv.flush()

            # ---- 摘要：每 2 秒一行，状态有变化时立刻一行 ----
            if mono - last_print >= 2.0:
                last_print = mono
                print("  [%6.1fs] %-10s st=%s %-8s trunk=%-6s wh=%-5s per=%d face=%d unc=%-16s fps=%.2f"
                      % (mono, scen or "-", st, text, trunk, wh,
                         persons, faces, unc or "-", fps))

            time.sleep(period)
    except KeyboardInterrupt:
        print("\n!! 手动中断")
    finally:
        f_csv.close()
        f_evt.close()
        print("-" * 74)
        print("采样 %d 条 / %.0f 秒，CSV: %s" % (n, time.time() - t0, csv_path))
        if args.snap > 0:
            print("抓帧 %d 张: %s" % (shot_n, shot_dir))


if __name__ == "__main__":
    main()
