"""probe_read_kpt.py —— 分行打印官方 person_keypoint_detect.py，分段看。

为什么分段读：mpremote/repl_exec 一次性吐 20KB 会把 REPL 刷爆，而且我只需要
「AI2D 怎么配」和「17 点怎么解」这两段，其余是显示代码，跟我无关。

第一段先看 0-79 行，摸清结构和输入尺寸。
"""

p = "/sdcard/examples/05-AI-Demo/person_keypoint_detect.py"

f = open(p)
lines = f.readlines()
f.close()

print("总行数 =", len(lines))
print("-" * 50)
for i in range(0, min(80, len(lines))):
    print("%3d|%s" % (i, lines[i].rstrip()))
