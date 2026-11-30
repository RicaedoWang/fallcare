BATCH = [
    ("/sdcard/examples/05-AI-Demo/face_recognition.py", 240, 341),
]
for path, a, b in BATCH:
    try:
        f = open(path, "r")
        lines = f.readlines()
        f.close()
    except Exception as e:
        print("!! %s: %s" % (path, e))
        continue
    print("### %s  共%d行" % (path.split("/")[-1], len(lines)))
    for i in range(a - 1, min(b, len(lines))):
        print("%3d| %s" % (i + 1, lines[i].rstrip()))
    print("### END")
