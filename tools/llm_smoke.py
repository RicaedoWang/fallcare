#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
llm_smoke.py —— 模型连通性与视觉能力实测

为什么要单独做这一步
--------------------
文档写"支持图片"是一回事，你的 key 能不能真的跑通是另一回事。这个脚本做三件事：
  1. 确认 deepseek-flash 这个模型名当前可用
  2. 确认它真的能读图（不是收了图但忽略）
  3. 量出单次复核的真实延迟与 token 消耗

第 2 条是重点：如果模型只是收下图片却不看，回答会和纯文本版本一模一样。
所以脚本同时跑"有图"和"无图"两版，对比结论是否不同。

用法
----
    python tools/llm_smoke.py
    python tools/llm_smoke.py --fake-fall     # 用自造的"倒地"示意图
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from server import config, review   # noqa: E402


def make_image(kind: str, out: Path) -> bytes:
    """用 PIL 画一张 320×240 的示意图。

    分辨率与端侧缩略图同规格，用来验证"这么小的图模型能不能看清"。
    """
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (320, 240), (34, 38, 44))
    d = ImageDraw.Draw(img)

    # 地面线
    d.rectangle([0, 180, 320, 240], fill=(52, 58, 66))

    if kind == "fall":
        # 横卧的人：躯干水平躺在地面上
        d.ellipse([62, 168, 92, 198], fill=(232, 200, 170))          # 头
        d.rectangle([92, 170, 250, 196], fill=(70, 110, 180))        # 躯干横躺
        d.line([100, 196, 96, 224], fill=(40, 60, 110), width=9)     # 腿
        d.line([240, 196, 252, 222], fill=(40, 60, 110), width=9)    # 另一条腿
        d.line([120, 178, 150, 158], fill=(40, 60, 110), width=8)    # 手臂摊开
    else:
        # 站立的人
        d.ellipse([146, 46, 176, 76], fill=(232, 200, 170))
        d.rectangle([150, 76, 172, 150], fill=(70, 110, 180))
        d.line([158, 150, 152, 200], fill=(40, 60, 110), width=9)
        d.line([166, 150, 172, 200], fill=(40, 60, 110), width=9)

    buf = Path(out)
    img.save(buf, format="JPEG", quality=80)
    return buf.read_bytes()


CTX = {
    "type": "fall",
    "stage": "suspected",
    "score": 0.72,
    "p_fall": 0.61,
    "trunk_deg": 58.0,
    "head_below_hip": 1,
    "frames": 12,
    "bbox": [60, 160, 200, 70],
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fake-fall", action="store_true", help="造一张倒地示意图")
    a = ap.parse_args()

    cfg = config.load()
    cfg.ensure_dirs()
    tmp = cfg.data_dir / "_smoke"
    tmp.mkdir(exist_ok=True)

    print("=" * 62)
    print("模型连通性实测  model=%s  base=%s" % (cfg.llm_model, cfg.llm_base_url))
    print("=" * 62)

    kind = "fall" if a.fake_fall else "stand"
    img_path = tmp / ("%s_320x240.jpg" % kind)
    img = make_image(kind, img_path)
    print("测试图: %s（%d 字节，320×240）" % (img_path.name, len(img)))

    print("\n[1] 纯文本复核（不看图）")
    t = review.review_text_only(CTX, cfg=cfg)
    print("    结论: %-9s 置信度 %.2f  延迟 %4dms  %s"
          % (t.get("verdict"), t.get("confidence", 0), t.get("latency_ms", 0),
             t.get("reason", "")))
    if t.get("error"):
        print("    失败详情:", t.get("reason"))
        return 1

    print("\n[2] 带图复核（看图）")
    v = review.review_thumb(img, CTX, cfg=cfg)
    print("    结论: %-9s 置信度 %.2f  延迟 %4dms  %s"
          % (v.get("verdict"), v.get("confidence", 0), v.get("latency_ms", 0),
             v.get("reason", "")))
    if v.get("tokens"):
        print("    token: %s" % v["tokens"])
    if v.get("error"):
        print("    失败详情:", v.get("reason"))
        return 1

    print("\n" + "-" * 62)
    print("两次结论是否不同: %s" % ("是（说明图片确实被读进去了）"
                                if t.get("verdict") != v.get("verdict")
                                else "否（可能图片被忽略，需人工核对）"))
    print("视觉复核延迟: %d ms" % v.get("latency_ms", 0))
    print("-" * 62)
    print("连通性: 通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
