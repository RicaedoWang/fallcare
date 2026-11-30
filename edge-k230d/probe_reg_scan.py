import sys

path = "/sdcard/examples/05-AI-Demo/face_registration.py"
f = open(path, "r")
lines = f.readlines()
f.close()
print("### %s 共%d行" % (path.split("/")[-1], len(lines)))
# 只打印含关键动作的行，附行号
KEYS = ("def ", "__main__", "input", "key", "GPIO", "fpioa", "register", "save", "argv",
        "while", "sleep", "click", "button", "touch", "db", "name", "snapshot", "display_mode")
for i, l in enumerate(lines):
    s = l.rstrip()
    low = s.lower()
    if any(k.lower() in low for k in KEYS):
        print("%3d| %s" % (i + 1, s))
print("### END")
