"""probe_read_kpt2.py —— 看 person_keypoint_detect.py 剩下的 80-120 行（main 流程）。

疑点：它的 preprocess() 被覆写成 nn.from_numpy(input_np)，完全没走 ai2d。
但 config_preprocess() 里明明配了 pad + resize 并 build 了。
要么 main 里手动调了 ai2d.run，要么 input_np 本身已经是 320x320。
这决定了我的脚本该怎么喂数据，猜错就是尺寸不匹配或者全黑。
"""

p = "/sdcard/examples/05-AI-Demo/person_keypoint_detect.py"
lines = open(p).readlines()
print("总行数 =", len(lines))
for i in range(78, len(lines)):
    print("%3d|%s" % (i, lines[i].rstrip()[:160]))
