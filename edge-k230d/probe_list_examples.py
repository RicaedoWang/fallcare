# 列出 /sdcard 下所有 AI 相关例程与资源，按目录打印
import os

ROOTS = ["/sdcard/examples"]
KEY = ("fall", "face", "pose", "kpt", "keypoint", "person", "body", "self", "detect", "yolo", "ai")


def walk(d, depth=0):
    if depth > 2:
        return
    try:
        names = os.listdir(d)
    except Exception as e:
        print("  " * depth + "[!] %s: %s" % (d, e))
        return
    names.sort()
    for n in names:
        p = d + "/" + n
        try:
            st = os.stat(p)
            isdir = (st[0] & 0x4000) != 0
        except Exception:
            continue
        pad = "  " * depth
        if isdir:
            print("%s[DIR] %s" % (pad, n))
            walk(p, depth + 1)
        else:
            low = n.lower()
            mark = " *" if any(k in low for k in KEY) else ""
            print("%s%-34s %8d%s" % (pad, n, st[6], mark))


print("=== /sdcard 根 ===")
try:
    for n in sorted(os.listdir("/sdcard")):
        print("  ", n)
except Exception as e:
    print("  err", e)

print()
print("=== examples 树（* = 疑似 AI 相关）===")
walk("/sdcard/examples")
