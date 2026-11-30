"""probe_read_face.py —— 只打印官方 face_recognition.py 的骨架行。

整份吐出来会刷爆 REPL，而且显示代码跟我无关。这里只捞：
  def / class 定义   —— 流程结构
  post_process       —— 后处理签名
  feature / compare / cos —— 特征怎么存、怎么比对
  db / json          —— 注册库存在哪
"""

import os

for fn in ("face_recognition.py", "face_detection.py"):
    p = "/sdcard/examples/05-AI-Demo/" + fn
    print("=" * 46)
    print(p)
    print("=" * 46)
    try:
        lines = open(p).readlines()
    except Exception as e:
        print("打不开:", e)
        continue
    print("总行数 =", len(lines))
    for i, l in enumerate(lines):
        s = l.strip()
        if not s:
            continue
        if (s.startswith("def ") or s.startswith("class ")
                or "post_process" in s
                or "feature" in s or "compare" in s or "cos" in s.lower()
                or "json" in s or "db" in s.lower() or "register" in s.lower()):
            print("%3d|%s" % (i, l.rstrip()[:150]))
