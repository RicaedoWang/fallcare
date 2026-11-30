# 读官方 face_registration.py 的注册主流程 + 查 db 目录 + 查两个识别模型大小
import os
PATH = "/sdcard/examples/05-AI-Demo/face_registration.py"
f = open(PATH, "r")
lines = f.readlines()
f.close()
print("### registration 共%d行" % len(lines))
# 只打 120 行以后（前面是 umeyama 样板，已经看过）
for i in range(119, len(lines)):
    print("%3d| %s" % (i + 1, lines[i].rstrip()))
print("### END")
print("--- db 目录 ---")
for d in ("/sdcard/examples/utils/db/", "/sdcard/face_db/"):
    try:
        print(d, "->", os.listdir(d))
    except Exception as e:
        print(d, "!!", e)
print("--- 模型大小 ---")
for k in ("face_recognition.kmodel", "face_recognition_mobile.kmodel",
          "face_detection_320.kmodel", "face_landmark.kmodel"):
    p = "/sdcard/examples/kmodel/" + k
    try:
        print(k, os.stat(p)[6])
    except Exception as e:
        print(k, "!!", e)
