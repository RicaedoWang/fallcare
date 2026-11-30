# 把 /sdcard/_c0.jpg 以 base64 吐到 stdout，本地解码肉眼比对 chn0(RGB565) 的真实颜色
import ubinascii
f = open("/sdcard/_c0.jpg", "rb")
d = f.read()
f.close()
print("LEN %d" % len(d))
print(ubinascii.b2a_base64(d).decode())
print("END")
