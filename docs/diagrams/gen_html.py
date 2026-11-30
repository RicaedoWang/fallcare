# -*- coding: utf-8 -*-
"""把三张 SVG 打包成一个可离线打开的 HTML：内嵌图 + 一键存 PNG/SVG + 打印。

为什么要内嵌而不是 <img src>：
  用 <img> 引外部 svg 再画进 canvas，file:// 下会把 canvas 标记为 tainted，
  toBlob 直接抛 SecurityError。内联 <svg> 序列化后再走 blob URL 才拿得到像素。
"""

import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIGS = [
    ("01-技术架构图.svg", "图 1 · 技术架构", "分层与数据流：端侧 → UART → 主机 → 家属端。看这张建立整体印象。"),
    ("02-代码地图.svg", "图 2 · 代码地图", "功能 → 文件 → 行号区块。找代码用这张，行号以函数名为准。"),
    ("03-全流程时序.svg", "图 3 · 全流程时序", "一次跌倒的 15 个环节：左边是传的数据，右边是方法与代码位置。"),
]


def strip_decl(svg: str) -> str:
    svg = re.sub(r"<\?xml[^>]*\?>\s*", "", svg)
    # 每个图给唯一 id 前缀，避免三张图里的 marker id 互相覆盖
    return svg


def main():
    blocks = []
    for i, (fname, title, desc) in enumerate(FIGS, 1):
        raw = (HERE / fname).read_text(encoding="utf-8")
        m = re.search(r'viewBox="0 0 (\d+) (\d+)"', raw)
        w, h = m.group(1), m.group(2)
        svg = strip_decl(raw)
        # marker id 加前缀，防止三张图同时内联时 id 冲突
        svg = svg.replace('id="arr"', 'id="arr%d"' % i).replace('url(#arr)', 'url(#arr%d)' % i)
        svg = svg.replace('id="arrB"', 'id="arrB%d"' % i).replace('url(#arrB)', 'url(#arrB%d)' % i)
        svg = svg.replace('id="arrG"', 'id="arrG%d"' % i).replace('url(#arrG)', 'url(#arrG%d)' % i)
        svg = svg.replace("<svg ", '<svg data-w="%s" data-h="%s" ' % (w, h), 1)

        blocks.append("""
<section class="fig" id="fig%d">
  <header>
    <div>
      <h2>%s</h2>
      <p class="desc">%s <span class="dim">（原始尺寸 %s × %s）</span></p>
    </div>
    <div class="btns">
      <button onclick="savePNG(%d)">存 PNG</button>
      <button onclick="saveSVG(%d)" class="ghost">存 SVG</button>
    </div>
  </header>
  <div class="canvas" id="wrap%d">%s</div>
</section>""" % (i, title, desc, w, h, i, i, i, svg))

    html = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>FallCare 架构图与代码地图</title>
<style>
  :root { --ink:#0f172a; --ink2:#334155; --muted:#64748b; --line:#e2e8f0; --accent:#4338ca; }
  * { box-sizing: border-box; }
  body {
    margin:0; padding:28px 22px 60px; background:#f1f5f9; color:var(--ink);
    font-family:'Microsoft YaHei','PingFang SC','Hiragino Sans GB',sans-serif;
  }
  .head { max-width:1560px; margin:0 auto 22px; }
  .head h1 { font-size:24px; margin:0 0 6px; letter-spacing:.3px; }
  .head p { margin:0; color:var(--muted); font-size:13px; line-height:1.7; }
  .fig {
    max-width:1560px; margin:0 auto 26px; background:#fff; border:1px solid var(--line);
    border-radius:14px; padding:18px 18px 22px; box-shadow:0 1px 3px rgba(15,23,42,.06);
  }
  .fig header { display:flex; justify-content:space-between; align-items:flex-start; gap:16px; margin-bottom:14px; }
  .fig h2 { font-size:17px; margin:0 0 4px; }
  .fig .desc { margin:0; font-size:12.5px; color:var(--ink2); line-height:1.6; max-width:1000px; }
  .dim { color:var(--muted); }
  .btns { display:flex; gap:8px; flex:0 0 auto; }
  button {
    font: inherit; font-size:12.5px; padding:7px 14px; border-radius:8px; cursor:pointer;
    border:1px solid var(--accent); background:var(--accent); color:#fff; transition:.15s;
  }
  button:hover { filter:brightness(1.08); }
  button.ghost { background:#fff; color:var(--accent); }
  button.ghost:hover { background:#eef2ff; }
  .canvas { overflow:auto; border:1px solid var(--line); border-radius:10px; background:#fff; }
  .canvas svg { display:block; width:100%; height:auto; }
  .tip {
    max-width:1560px; margin:0 auto 18px; font-size:12.5px; color:var(--ink2);
    background:#fffbeb; border:1px solid #fde68a; border-radius:10px; padding:12px 16px; line-height:1.75;
  }
  .tip b { color:#a16207; }
  @media print {
    body { background:#fff; padding:0; }
    .head, .tip { display:none; }
    .fig { border:none; box-shadow:none; page-break-after:always; padding:0; margin:0; }
    .btns { display:none; }
    .canvas { border:none; overflow:visible; }
    .canvas svg { width:100%; }
  }
</style>
</head>
<body>

<div class="head">
  <h1>FallCare 端云协同家庭看护系统 · 架构与代码地图</h1>
  <p>三张图对应三件事：系统怎么分层（图1）、功能代码在哪个文件哪一段（图2）、一次跌倒的数据怎么流（图3）。
     点右上角按钮可分别保存 PNG / SVG；也可以直接 Ctrl+P 存 PDF。</p>
</div>

<div class="tip">
  <b>关于行号</b>：图 2 的行号是按当前仓库实际代码量的（wc -l 与 grep 核对）。代码一改，行号就会漂——
  检索时<b>以函数名为准、行号为辅</b>。文件名永远准。
</div>
__BODY__

<script>
function svgEl(i) {
  return document.querySelector('#wrap' + i + ' svg');
}

function serialize(i) {
  var el = svgEl(i).cloneNode(true);
  el.setAttribute('xmlns', 'http://www.w3.org/2000/svg');
  el.setAttribute('xmlns:xlink', 'http://www.w3.org/1999/xlink');
  return new XMLSerializer().serializeToString(el);
}

function download(blob, name) {
  var a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = name;
  document.body.appendChild(a);
  a.click();
  setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 1500);
}

function saveSVG(i) {
  var s = serialize(i);
  download(new Blob([s], { type: 'image/svg+xml;charset=utf-8' }), 'FallCare-' + i + '.svg');
}

function savePNG(i) {
  var el = svgEl(i);
  var w = parseInt(el.getAttribute('data-w') || el.viewBox.baseVal.width, 10);
  var h = parseInt(el.getAttribute('data-h') || el.viewBox.baseVal.height, 10);
  var scale = 2;   // 2 倍图，投屏和打印都够
  var s = serialize(i);
  var blob = new Blob([s], { type: 'image/svg+xml;charset=utf-8' });
  var url = URL.createObjectURL(blob);
  var img = new Image();
  img.onload = function () {
    var c = document.createElement('canvas');
    c.width = w * scale;
    c.height = h * scale;
    var ctx = c.getContext('2d');
    ctx.fillStyle = '#ffffff';
    ctx.fillRect(0, 0, c.width, c.height);
    ctx.drawImage(img, 0, 0, c.width, c.height);
    URL.revokeObjectURL(url);
    try {
      c.toBlob(function (b) {
        if (!b) { alert('导出失败，请改用「存 SVG」或用浏览器打印成 PDF'); return; }
        download(b, 'FallCare-' + i + '.png');
      }, 'image/png');
    } catch (e) {
      alert('浏览器拒绝导出：' + e.message + '\\n请改用「存 SVG」或用 Ctrl+P 存 PDF。');
    }
  };
  img.onerror = function () {
    alert('图片解析失败，请直接用「存 SVG」。');
  };
  img.src = url;
}
</script>
</body>
</html>
"""
    html = html.replace("__BODY__", "".join(blocks))

    out = HERE / "架构与代码地图.html"
    out.write_text(html, encoding="utf-8")
    print("wrote", out.name, len(html.encode("utf-8")), "bytes")


if __name__ == "__main__":
    main()
