#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gen_label_page.py —— 生成一个双击就能用的标注页。

## 为什么不用「打开 CSV，一张张看图，手填 label」

那是方案原稿的写法，实测做不下去：100 条 × 8 帧 = 800 张图，切一次窗口、
记一次 id、回 Excel 敲一个词，单条要 1 分钟以上，标到第 20 条就会开始糊弄。
标注集一旦糊弄，precision 就是假的。

所以做成一个页面：一次一条、多帧并排、键盘 1-7 打标即跳下一条，
进度自动存 localStorage，标完一键导出 CSV。

## 两个刻意的设计

**1. 盲标：页面不显示已有的视觉复核结论。**
抽样池里 51% 的样本已有 `not_fall` 复核结论。如果页面把它亮出来，
人会不自觉地顺着它点——那样得到的不是独立判断，只是给模型的话盖章。
verdict 只在导出的 CSV 里带着，留给 `eval_labeled.py` 事后对比一致率。

**2. 数据内嵌、图片走相对路径，不起后端。**
JSON 直接写进 HTML，`<img src="../data/thumbs/xxx.jpg">`。
双击 `web/label.html` 就能标，不依赖 FastAPI、不依赖端口、断网也能用。

## 用法

    python -u tools/gen_label_page.py
    # 然后双击 web/label.html
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "data" / "label_set.json"
OUT = ROOT / "web" / "label.html"

TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FallCare 标注台</title>
<style>
  :root{
    --bg:#16181d; --panel:#1e2128; --line:#2c3038; --fg:#e6e8ec; --dim:#8b93a1;
    --red:#e5484d; --gray:#4a5568; --amber:#d97706; --ok:#2f9e44;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--fg);
       font:14px/1.55 "Segoe UI","Microsoft YaHei",system-ui,sans-serif}
  header{position:sticky;top:0;z-index:9;background:var(--panel);
         border-bottom:1px solid var(--line);padding:10px 16px}
  .row{display:flex;align-items:center;gap:14px;flex-wrap:wrap}
  .grow{flex:1}
  h1{font-size:15px;margin:0;font-weight:600;letter-spacing:.3px}
  .badge{font-size:12px;color:var(--dim);border:1px solid var(--line);
         border-radius:20px;padding:1px 10px}
  .btn{background:#2a2f38;color:var(--fg);border:1px solid var(--line);
       border-radius:8px;padding:7px 14px;cursor:pointer;font-size:13px}
  .btn:hover{background:#333a45}
  .btn:disabled{opacity:.4;cursor:not-allowed}
  .bar{height:5px;background:#282c34;border-radius:3px;overflow:hidden;margin-top:9px}
  .bar i{display:block;height:100%;width:0;background:linear-gradient(90deg,#2f9e44,#63e6be);
         transition:width .25s}
  main{padding:14px 16px 120px;max-width:1320px;margin:0 auto}
  .meta{display:flex;gap:18px;flex-wrap:wrap;align-items:baseline;
        font-size:13px;color:var(--dim);margin-bottom:10px}
  .meta b{color:var(--fg);font-weight:600}
  .warn{color:var(--amber)}
  .grid{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}
  @media(max-width:900px){.grid{grid-template-columns:repeat(2,1fr)}}
  .cell{position:relative;background:#000;border:1px solid var(--line);
        border-radius:8px;overflow:hidden;cursor:zoom-in;aspect-ratio:4/3}
  .cell img{width:100%;height:100%;object-fit:cover;display:block}
  .cell .t{position:absolute;left:6px;bottom:5px;background:rgba(0,0,0,.72);
           color:#fff;font-size:11px;padding:1px 6px;border-radius:4px;
           font-variant-numeric:tabular-nums}
  .cell .n{position:absolute;right:6px;top:5px;background:rgba(0,0,0,.72);
           color:#aab;font-size:11px;padding:1px 6px;border-radius:4px}
  .labels{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-top:14px}
  @media(max-width:900px){.labels{grid-template-columns:repeat(2,1fr)}}
  .lb{display:flex;flex-direction:column;gap:2px;align-items:flex-start;
      background:#23272f;border:1px solid var(--line);border-radius:9px;
      padding:9px 12px;cursor:pointer;text-align:left;color:var(--fg)}
  .lb:hover{border-color:#4d5666;background:#2a2f38}
  .lb .k{font-size:11px;color:var(--dim);font-variant-numeric:tabular-nums}
  .lb .v{font-size:13.5px;font-weight:600}
  .lb.hot{border-color:var(--red)} .lb.hot .v{color:var(--red)}
  .lb.amb{border-color:#7a4a0a} .lb.amb .v{color:var(--amber)}
  .lb.sel{background:#31394a;border-color:#6b7a94}
  footer{position:fixed;left:0;right:0;bottom:0;background:var(--panel);
         border-top:1px solid var(--line);padding:9px 16px}
  .kbd{display:inline-block;background:#2a2f38;border:1px solid var(--line);
       border-bottom-width:2px;border-radius:5px;padding:0 6px;font-size:11.5px;
       font-family:ui-monospace,Consolas,monospace;color:#c3c9d4}
  .hint{font-size:12.5px;color:var(--dim);display:flex;gap:16px;flex-wrap:wrap;
        align-items:center}
  #zoom{position:fixed;inset:0;background:rgba(0,0,0,.93);display:none;
        align-items:center;justify-content:center;z-index:99;cursor:zoom-out}
  #zoom img{max-width:96vw;max-height:94vh;border-radius:6px}
  #done{display:none;background:#1a2b1f;border:1px solid #2f9e44;color:#9be9a8;
        padding:10px 14px;border-radius:8px;margin-top:12px;font-size:13px}
</style>
</head>
<body>
<header>
  <div class="row">
    <h1>FallCare 标注台</h1>
    <span class="badge" id="prog">0 / 0</span>
    <span class="badge" id="stat">已标 0</span>
    <span class="grow"></span>
    <button class="btn" id="prev">← 上一条</button>
    <button class="btn" id="skip">跳过（空格）</button>
    <button class="btn" id="next">下一条 →</button>
    <button class="btn" id="export">导出 CSV</button>
    <button class="btn" id="reset" title="清空本机所有标注">重置</button>
  </div>
  <div class="bar"><i id="barfill"></i></div>
</header>

<main>
  <div class="meta" id="meta"></div>
  <div class="grid" id="grid"></div>
  <div class="labels" id="labels"></div>
  <div id="done"></div>
</main>

<footer>
  <div class="hint">
    <span><span class="kbd">1</span>~<span class="kbd">8</span> 打标并自动下一条</span>
    <span><span class="kbd">←</span> <span class="kbd">→</span> 翻页</span>
    <span><span class="kbd">空格</span> 跳过</span>
    <span><span class="kbd">Esc</span> 关大图</span>
    <span>标注自动存在浏览器里，刷新不丢</span>
    <span style="color:#6b7280">图片打不开就在文件管理器里双击 label.html（预览面板访问不到 ../data/）</span>
  </div>
</footer>

<div id="zoom"><img alt=""></div>

<script>
const DATA = __DATA__;
const IMG_BASE = "../data/thumbs/";
const STORE = "fallcare_label_v1";
const LABEL_ORDER = ["real_fall","lie_on_floor","lie_on_furniture","sit","bend","stand","other","can_not_tell"];
const LABEL_TEXT = __LABELS__;
const HOT = new Set(["real_fall"]);
const AMB = new Set(["can_not_tell","lie_on_floor"]);

let marks = {};
try { marks = JSON.parse(localStorage.getItem(STORE) || "{}"); } catch(e){ marks = {}; }
let idx = 0;
const N = DATA.events.length;

function save(){ localStorage.setItem(STORE, JSON.stringify(marks)); }
function markedCount(){ return Object.keys(marks).length; }

function fmtT(t){
  if (t === null || t === undefined) return "?";
  return (t >= 0 ? "+" : "") + t.toFixed(1) + "s";
}

function render(){
  const e = DATA.events[idx];
  document.getElementById("prog").textContent = (idx + 1) + " / " + N;
  const mc = markedCount();
  document.getElementById("stat").textContent = "已标 " + mc;
  document.getElementById("barfill").style.width = (100 * mc / N) + "%";
  document.getElementById("prev").disabled = (idx === 0);

  const trunk = (e.trunk_deg === null || e.trunk_deg === undefined || e.trunk_deg < 0)
    ? '<span class="warn">未测</span>' : e.trunk_deg.toFixed(1) + "°";
  document.getElementById("meta").innerHTML =
    '<span>事件 <b>#' + e.id + '</b></span>' +
    '<span>' + (e.ts_str || "-") + '</span>' +
    '<span>score <b>' + (e.score === null ? "-" : Number(e.score).toFixed(2)) + '</b></span>' +
    '<span>躯干角 <b>' + trunk + '</b></span>' +
    '<span>共 ' + e.n_frames + ' 帧，显示 ' + e.frames.length + ' 帧</span>';

  const g = document.getElementById("grid");
  // 图片双通道：
  //   ① 默认走相对路径 ../data/thumbs/ —— 双击本地 HTML 时有效，不需要后端
  //   ② onerror 回退到 /api/events/{id}/frame/{i} —— 在 WorkBuddy 预览面板
  //      (http://127.0.0.1:xxxx/static-html/...) 里相对路径会 404，此时靠后端取图
  // 内联 onerror 是刻意的：用 innerHTML 插入的 img 会立刻开始加载，
  // 等插入完再 addEventListener 可能已经错过 error 事件。
  g.innerHTML = e.frames.map((f, i) =>
    '<div class="cell" data-i="' + i + '">' +
      '<img loading="eager" src="' + IMG_BASE + f.file + '" alt="' + f.file + '"' +
      ' onerror="if(!this.dataset.fb){this.dataset.fb=1;' +
      'this.src=\'/api/events/' + e.id + '/frame/' + f.i + '\';}">' +
      '<span class="t">' + fmtT(f.t) + '</span>' +
      '<span class="n">' + (i + 1) + '</span>' +
    '</div>').join("");

  const cur = marks[String(e.id)] || null;
  document.getElementById("labels").innerHTML = LABEL_ORDER.map((k, i) => {
    const cls = "lb" + (HOT.has(k) ? " hot" : "") + (AMB.has(k) ? " amb" : "") +
                (cur === k ? " sel" : "");
    return '<button class="' + cls + '" data-k="' + k + '">' +
             '<span class="k">' + (i + 1) + '</span>' +
             '<span class="v">' + (LABEL_TEXT[k] || k) + '</span>' +
           '</button>';
  }).join("");

  const done = document.getElementById("done");
  if (mc >= N) {
    done.style.display = "block";
    done.textContent = "全部 " + N + " 条已标注。点右上角「导出 CSV」，再跑 tools/eval_labeled.py 算 precision。";
  } else if (mc > 0 && mc % 20 === 0) {
    done.style.display = "block";
    done.textContent = "已标 " + mc + " 条。别忘了中途导出一次 CSV 留底（浏览器数据清掉就没了）。";
  } else {
    done.style.display = "none";
  }
  preload();
}

function preload(){
  const nx = DATA.events[idx + 1];
  if (!nx) return;
  nx.frames.forEach(f => { const im = new Image(); im.src = IMG_BASE + f.file; });
}

function mark(label){
  const e = DATA.events[idx];
  marks[String(e.id)] = label;
  save(); render();
  if (idx < N - 1) { idx++; render(); }
}
function go(d){
  const n = idx + d;
  if (n >= 0 && n < N) { idx = n; render(); }
}

document.getElementById("labels").addEventListener("click", ev => {
  const b = ev.target.closest(".lb");
  if (b) mark(b.dataset.k);
});
document.getElementById("grid").addEventListener("click", ev => {
  const c = ev.target.closest(".cell");
  if (!c) return;
  const f = DATA.events[idx].frames[+c.dataset.i];
  const z = document.getElementById("zoom");
  z.querySelector("img").src = IMG_BASE + f.file;
  z.style.display = "flex";
});
document.getElementById("zoom").addEventListener("click", () => {
  document.getElementById("zoom").style.display = "none";
});
document.getElementById("prev").onclick = () => go(-1);
document.getElementById("next").onclick = () => go(1);
document.getElementById("skip").onclick = () => go(1);

document.getElementById("export").onclick = () => {
  const head = ["event_id","ts","score","trunk_deg","label","verdict","confidence"];
  const lines = [head.join(",")];
  DATA.events.forEach(e => {
    const lb = marks[String(e.id)] || "";
    if (!lb) return;
    const vd = e.verdict || {};
    const cell = v => '"' + String(v === null || v === undefined ? "" : v).replace(/"/g,'""') + '"';
    lines.push([e.id, cell(e.ts_str), e.score, e.trunk_deg, cell(lb),
                cell(vd.verdict || ""), vd.confidence === undefined ? "" : vd.confidence].join(","));
  });
  const blob = new Blob(["\ufeff" + lines.join("\n")], {type:"text/csv;charset=utf-8"});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  const d = new Date();
  const pad = n => String(n).padStart(2,"0");
  a.download = "labels_done_" + d.getFullYear() + pad(d.getMonth()+1) + pad(d.getDate()) +
               "_" + pad(d.getHours()) + pad(d.getMinutes()) + ".csv";
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 4000);
};

document.getElementById("reset").onclick = () => {
  if (!confirm("清空本机全部标注？这一步不可撤销。")) return;
  marks = {}; save(); idx = 0; render();
};

document.addEventListener("keydown", ev => {
  if (ev.key === "Escape") {
    document.getElementById("zoom").style.display = "none";
    return;
  }
  if (ev.key === "ArrowLeft")  { go(-1); return; }
  if (ev.key === "ArrowRight") { go(1);  return; }
  if (ev.key === " ")          { ev.preventDefault(); go(1); return; }
  const n = parseInt(ev.key, 10);
  if (n >= 1 && n <= LABEL_ORDER.length) {
    ev.preventDefault();
    mark(LABEL_ORDER[n - 1]);
  }
});

render();
</script>
</body>
</html>
"""


def main() -> int:
    if not SRC.exists():
        print("找不到 %s，先跑 tools/build_label_set.py" % SRC.relative_to(ROOT))
        return 1
    data = json.loads(SRC.read_text(encoding="utf-8"))

    # 只内嵌页面真正要用的字段。
    # 为什么要剔：`ts` 是 13 位毫秒时间戳，会被手机号扫描规则（1[3-9]\d{9}）
    # 误命中，每次提交都要人工排除一遍，纯属噪音。页面只用 ts_str，用不到 ts；
    # `upright_ago_ms` 也不显示。剔掉顺带把页面从 61 KB 压到 45 KB。
    slim = [{"id": e["id"], "ts_str": e.get("ts_str"), "track": e.get("track"),
             "score": e.get("score"), "trunk_deg": e.get("trunk_deg"),
             "verdict": e.get("verdict"), "frames": e["frames"],
             "n_frames": e.get("n_frames")}
            for e in data["events"]]

    # 内嵌进 <script> 必须转义 </script>，否则提前闭合整个脚本块
    payload = json.dumps(slim, ensure_ascii=False, separators=(",", ":"))
    payload = payload.replace("</", "<\\/")
    labels = json.dumps(data["meta"].get("labels", {}), ensure_ascii=False)
    labels = labels.replace("</", "<\\/")

    html = TEMPLATE.replace("__DATA__", payload).replace("__LABELS__", labels)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(html, encoding="utf-8")

    n = len(data["events"])
    frames = sum(len(e["frames"]) for e in data["events"])
    print("已生成 %s" % OUT.relative_to(ROOT))
    print("  事件 %d 条 / 帧样本 %d 张 / 页面 %.0f KB" % (n, frames, OUT.stat().st_size / 1024))
    print("  图片基路径: ../data/thumbs/（相对 web/ 目录）")
    print()
    print("  双击打开 web/label.html 即可标注；键盘 1~8 打标、←→ 翻页、空格跳过。")
    print("  标的进度存在浏览器 localStorage，标完点「导出 CSV」。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
