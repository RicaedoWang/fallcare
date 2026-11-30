#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
md2html.py —— 把项目里的 Markdown 说明书转成 A4 排版的单文件 HTML

为什么不用现成的 md 预览器：
  1. 要能直接 Ctrl+P 存 PDF，表格不能跨页断开；
  2. 中文字体、字号、行高要按 A4 调，默认样式打出来难看；
  3. 单文件、无外链，发给别人也不会掉样式。

用法：
    python tools/md2html.py 输入.md 输出.html --title "标题" --subtitle "副标题"
"""

from __future__ import annotations

import argparse
import html
import re
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import markdown

CSS = """
:root{
  --ink:#1a1a1a; --muted:#5b6472; --line:#d8dde5; --bg:#ffffff;
  --accent:#1f2937; --danger:#c0392b; --code-bg:#f5f6f8;
}
*{box-sizing:border-box}
@page{ size:A4; margin:16mm 15mm 16mm 15mm; }
html{-webkit-print-color-adjust:exact; print-color-adjust:exact}
body{
  margin:0; background:#eef0f3; color:var(--ink);
  font-family:"Microsoft YaHei","PingFang SC","Hiragino Sans GB","Source Han Sans SC",sans-serif;
  font-size:10.5pt; line-height:1.72;
}
.page{ width:210mm; min-height:297mm; margin:0 auto; background:var(--bg); padding:16mm 15mm; }
@media print{
  body{background:#fff}
  .page{width:auto; min-height:0; margin:0; padding:0; box-shadow:none}
  .no-print{display:none !important}
}

/* ---------- 封面 ---------- */
.cover{ border-bottom:3px solid var(--accent); padding-bottom:14px; margin-bottom:26px; }
.cover h1{ font-size:23pt; line-height:1.28; margin:0 0 10px; letter-spacing:.3px; }
.cover .sub{ color:var(--muted); font-size:10.5pt; line-height:1.9; }
.cover .meta{ margin-top:12px; font-size:9pt; color:var(--muted); }
.cover .meta span{ display:inline-block; margin-right:18px; }

/* ---------- 标题 ---------- */
h1,h2,h3,h4{ font-weight:700; line-height:1.35; page-break-after:avoid; }
h1{
  font-size:17pt; margin:30px 0 16px; padding:8px 0 7px;
  border-top:2px solid var(--accent); border-bottom:1px solid var(--line);
  color:#111;
}
h2{
  font-size:15pt; margin:26px 0 12px; padding-left:10px;
  border-left:4px solid var(--accent);
}
h3{ font-size:12pt; margin:18px 0 8px; color:#111; }
h4{ font-size:10.8pt; margin:14px 0 6px; color:#333; }
p{ margin:8px 0; }
strong{ font-weight:700; }

/* ---------- 表格 ---------- */
table{
  width:100%; border-collapse:collapse; margin:12px 0 16px;
  font-size:9.2pt; line-height:1.6;
  page-break-inside:avoid;
}
th,td{ border:1px solid var(--line); padding:6px 8px; text-align:left; vertical-align:top; }
th{ background:#f0f2f5; font-weight:700; white-space:nowrap; }
tbody tr:nth-child(even){ background:#fafbfc; }
td code, th code{ font-size:8.6pt; }

/* ---------- 代码 ---------- */
code{
  font-family:Consolas,"Cascadia Mono","SFMono-Regular",monospace;
  background:var(--code-bg); padding:1px 4px; border-radius:3px; font-size:9pt;
  border:1px solid #e8eaee;
}
pre{
  background:var(--code-bg); border:1px solid var(--line); border-left:3px solid #9aa3b0;
  border-radius:4px; padding:10px 12px; overflow-x:auto;
  font-size:8.8pt; line-height:1.55; page-break-inside:avoid; margin:10px 0 14px;
}
pre code{ background:none; border:none; padding:0; font-size:inherit; }

/* ---------- 引用 ---------- */
blockquote{
  margin:12px 0; padding:9px 14px; background:#fbfaf5;
  border-left:3px solid #c9a227; color:#3a3a3a; font-size:10pt;
}
blockquote p{ margin:4px 0; }

/* ---------- 列表 ---------- */
ul,ol{ margin:8px 0 12px; padding-left:22px; }
li{ margin:4px 0; }
li>p{ margin:2px 0; }

/* ---------- 分隔线 ---------- */
hr{ border:none; border-top:1px solid var(--line); margin:22px 0; }

/* ---------- 目录 ---------- */
.toc{ background:#f7f8fa; border:1px solid var(--line); border-radius:5px; padding:12px 18px; margin:0 0 22px; }
.toc .toc-title{ font-weight:700; font-size:11pt; margin-bottom:6px; }
.toc ul{ list-style:none; padding-left:0; margin:0; font-size:9.6pt; }
.toc li{ margin:2px 0; }
.toc li.lv1 > a{ font-weight:700; color:#111; }
.toc li.lv1{ margin-top:7px; }
.toc li.lv2{ padding-left:16px; }
.toc li.lv3{ padding-left:32px; color:#5b6472; }
.toc a{ color:#243042; text-decoration:none; }
/* 目录后紧跟的"文档信息"段落，加条虚线让它自成一块 */
.toc + p{
  margin:16px 0 22px; padding-top:12px; border-top:1px dashed var(--line);
  color:var(--muted); font-size:9.4pt; line-height:1.85;
}

a{ color:#1d4ed8; text-decoration:none; word-break:break-all; }
.del{ background:#fdecec; color:#9b1c1c; padding:1px 3px; border-radius:2px; text-decoration:line-through; }
.tag{ display:inline-block; font-size:8pt; padding:0 5px; border-radius:3px; background:#eef1f6; color:#38455a; border:1px solid #dbe0e8; }
"""

TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>{css}</style>
</head>
<body>
<div class="page">
  <div class="cover">
    <h1>{title}</h1>
    <div class="sub">{subtitle}</div>
    <div class="meta">{meta}</div>
  </div>
{toc}
{body}
</div>
</body>
</html>
"""


def _flatten_toc(tokens):
    """把嵌套的 toc 树拍平成 [(level, name, id)]，同时统计 h1 数量。

    拍平是必要的：不同文档的树深浅不一，按树递归很容易在"删掉封面 h1 时
    把它的子节点一起删掉"这种地方翻车。
    """
    items = []

    def walk(nodes):
        for t in nodes:
            items.append((t.get("level", 1), t["name"], t["id"]))
            walk(t.get("children", []))

    walk(tokens)
    # 只把"像标题的 h1"计入统计：正文里一行 `> #10 ...` 也会被解析成 h1，
    # 用长度 40 字把它挡掉，免得整份目录被误判成"手册结构"。
    h1_count = sum(
        1 for lv, name, _ in items if lv == 1 and len(name) <= 40
    )
    return items, h1_count


def build_toc(tokens):
    """目录：拍平 → 定深度 → 归一化层级 → 出 ul。

    深度规则：
      · 全文只有 1 个 h1（当封面标题用）→ 收 h2/h3，即"章 + 节"；
      · 有多个 h1 → 只收 h1，否则「操作 / 应该看到 / 卡住了怎么办」
        这类固定小标题会把目录灌满。
    """
    items, h1_count = _flatten_toc(tokens)

    # 第一个 h1 是封面标题（正文里已被删除），目录不再重复
    if items and items[0][0] == 1 and len(items[0][1]) <= 40:
        items = items[1:]

    if not items:
        return ""

    max_lv = 1 if h1_count > 1 else 3
    items = [(lv, n, i) for lv, n, i in items if lv <= max_lv]
    # 顺手挡掉被误解析成 h1 的正文长句
    items = [(lv, n, i) for lv, n, i in items if not (lv == 1 and len(n) > 40)]
    if not items:
        return ""

    # 归一化：最浅的那层显示为 lv1，往下依次 lv2 / lv3
    base = min(lv for lv, _, _ in items)
    out = ['<div class="toc"><div class="toc-title">目录</div><ul>']
    for lv, name, tid in items:
        cls = min(lv - base + 1, 3)
        out.append(
            f'<li class="lv{cls}"><a href="#{tid}">{html.escape(name)}</a></li>'
        )
    out.append("</ul></div>")
    return "".join(out)


def convert(md_text: str, title: str, subtitle: str, meta: str) -> str:
    md = markdown.Markdown(
        extensions=["tables", "fenced_code", "toc", "attr_list", "sane_lists", "nl2br"],
        extension_configs={"toc": {"toc_depth": "1-3"}},
    )
    body = md.convert(md_text)

    # 去掉正文里重复的一级标题（封面已经有了）
    body = re.sub(r"<h1[^>]*>.*?</h1>", "", body, count=1, flags=re.S)

    # 目录用 toc 扩展的 token 重建（比解析 HTML 稳）
    toc = build_toc(md.toc_tokens)

    # 让 h2 之前强制分页的样式只作用于打印，避免网页版太空
    return TEMPLATE.format(title=html.escape(title), subtitle=subtitle,
                           meta=meta, css=CSS, toc=toc, body=body)


def main():
    ap = argparse.ArgumentParser(description="Markdown → A4 单文件 HTML")
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("--title", default="")
    ap.add_argument("--subtitle", default="")
    ap.add_argument("--meta", default="")
    args = ap.parse_args()

    src = Path(args.src)
    text = src.read_text(encoding="utf-8")
    title = args.title or src.stem
    out = convert(text, title, args.subtitle, args.meta)
    Path(args.dst).write_text(out, encoding="utf-8")
    print(f"[ok] {src.name} -> {args.dst}  ({len(out):,} chars)")


if __name__ == "__main__":
    main()
