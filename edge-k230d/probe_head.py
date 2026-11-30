import sys

path = sys.argv[1] if len(sys.argv) > 1 else "/sdcard/examples/05-AI-Demo/falldown_detect.py"
a = int(sys.argv[2]) if len(sys.argv) > 2 else 0
b = int(sys.argv[3]) if len(sys.argv) > 3 else 9999

f = open(path, "r")
lines = f.readlines()
f.close()
print("### %s 共 %d 行，显示 %d-%d" % (path, len(lines), a, b))
for i in range(a, min(b, len(lines))):
    print("%3d| %s" % (i + 1, lines[i].rstrip()))
