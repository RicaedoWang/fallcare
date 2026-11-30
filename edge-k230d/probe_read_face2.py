# 读官方 face_recognition.py 的 121~341 行（注册/比对/db 格式都在这一段）
PATH = "/sdcard/examples/05-AI-Demo/face_recognition.py"
a, b = 121, 341
f = open(PATH, "r")
lines = f.readlines()
f.close()
print("### %s 共%d行" % (PATH.split("/")[-1], len(lines)))
for i in range(a - 1, min(b, len(lines))):
    print("%3d| %s" % (i + 1, lines[i].rstrip()))
print("### END")
