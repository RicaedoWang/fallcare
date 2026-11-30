# 看 AIBase.py 的构造/依赖，判断能否脱离 PipeLine 复用官方人脸类
import os
P = "/sdcard/libs/AIBase.py"
f = open(P, "r")
lines = f.readlines()
f.close()
print("### AIBase.py 共%d行" % len(lines))
for i, ln in enumerate(lines):
    print("%3d| %s" % (i + 1, ln.rstrip()))
print("### END")
print("--- db_img ---")
for d in ("/sdcard/examples/utils/db_img/", "/sdcard/examples/utils/"):
    try:
        print(d, "->", os.listdir(d)[:20])
    except Exception as e:
        print(d, "!!", e)
