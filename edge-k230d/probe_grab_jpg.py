# 把 /sdcard/_snap0.jpg 以 base64 吐到 stdout，本地解码看画面
import ubinascii
f = open("/sdcard/_snap0.jpg", "rb")
d = f.read()
f.close()
print("LEN %d" % len(d))
print(ubinascii.b2a_base64(d).decode())
print("END")
