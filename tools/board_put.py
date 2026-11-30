#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""board_put.py —— 把本地文件写进板子 /sdcard，走 raw REPL + base64。

为什么不用 mpremote fs cp：实测它会静默失败（exit 0 但文件没落地），
而且板内脚本抛异常时可能卡在 raw REPL 不出来。这里复用已经验证过的
repl_exec.Repl，一段一段 base64 写进去，每段都要求板子回执。

用法：
    python tools/board_put.py edge-k230d/ai_mix.py /sdcard/ai_mix.py

写临时文件再改名，不是多此一举
--------------------------------
直接 open(目标,'wb') 会先把目标截成 0 字节。半路失败（参数写错、串口超时），
板子上就只剩一个空文件，原来能跑的那份也没了。更糟的是异常路径下 write 失败、
f 没机会 close，句柄悬在 FAT 上：之后 open 报 EBUSY(16)，remove 也报 EBUSY，
最后把小核拖进不可中断的 IO 等待——Ctrl-C 不响应，msh 的 reboot 也救不回来，
只能物理 RESET。这套流程就是这么被教出来的。

所以：写 <remote>.new，逐段校验，大小对上了才 remove+rename 覆盖。
"""

import base64
import os
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from repl_exec import Repl, BoardTimeout  # noqa: E402

CHUNK = 3000


def put(local, remote):
    with open(local, "rb") as fh:
        raw = fh.read()

    tmp = remote + ".new"
    b64 = base64.b64encode(raw).decode("ascii")
    chunks = [b64[i:i + CHUNK] for i in range(0, len(b64), CHUNK)]
    print("本地 %d 字节 -> base64 %d 字符，分 %d 段 -> %s"
          % (len(raw), len(b64), len(chunks), tmp))

    try:
        r = Repl()
    except Exception as exc:
        print("[FATAL] 打开 COM3 失败：%s" % exc)
        print("       板子可能正在跑脚本占着 REPL，先 Ctrl-C 或整板复位")
        return 1

    t0 = time.time()
    try:
        for i, seg in enumerate(chunks):
            mode = "wb" if i == 0 else "ab"
            # try/finally 保证无论如何都 close。漏一个 close，FAT 句柄悬着，
            # 下一次 open 就是 EBUSY，然后整颗小核陪葬。
            # binascii.a2b_base64 只吃 bytes，传 str 会报 can't convert str to int。
            src = (
                "import binascii\n"
                "f = None\n"
                "try:\n"
                "    f = open(%r, %r)\n"
                "    f.write(binascii.a2b_base64((%r).encode()))\n"
                "finally:\n"
                "    if f is not None:\n"
                "        f.close()\n"
                "print('SEG %s')\n" % (tmp, mode, seg, str(i))
            )
            try:
                out, err = r.exec(src)
            except BoardTimeout as exc:
                print("[TIMEOUT] 第 %d 段失败，已收到 %d 字节" % (i, len(exc.buf)))
                print(exc.buf.decode("utf-8", "replace")[-500:])
                return 2
            if err.strip():
                print("[board stderr] 第 %d 段：%s" % (i, err.strip()[:400]))
                return 2
            if ("SEG %s" % i) not in out:
                print("[怪] 第 %d 段没回执，收到的是：%r" % (i, out[:200]))
                return 2
            print("  %d/%d ok" % (i + 1, len(chunks)))

        # 大小对得上才允许改名。对不上还去 rename，等于用半截脚本覆盖能跑的那份。
        out, err = r.exec(
            "import os\n"
            "try:\n"
            "    print('SIZE', os.stat(%r)[6])\n"
            "except Exception:\n"
            "    print('SIZE -1')\n" % tmp
        )
        idx = out.find("SIZE ")
        digits = ""
        if idx >= 0:
            for ch in out[idx + 5:]:
                if ch.isdigit():
                    digits += ch
                else:
                    break
        size = int(digits) if digits else -1
        if size != len(raw):
            print("板内大小 %d / 本地 %d -> 不一致，未覆盖原文件" % (size, len(raw)))
            return 3

        out, err = r.exec(
            "import os\n"
            "try:\n"
            "    os.remove(%r)\n"
            "except Exception:\n"
            "    pass\n"
            "try:\n"
            "    os.rename(%r, %r)\n"
            "    print('RENAMED')\n"
            "except Exception as e:\n"
            "    print('RENAME_FAIL', e)\n" % (remote, tmp, remote)
        )
        if "RENAMED" not in out:
            print("[FAIL] 改名失败：%r" % out[-200:])
            return 4

        print("写入完成：%s（%d 字节），耗时 %.1fs" % (remote, len(raw), time.time() - t0))
        return 0
    finally:
        r.close()


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return 0
    return put(sys.argv[1], sys.argv[2])


if __name__ == "__main__":
    sys.exit(main())
