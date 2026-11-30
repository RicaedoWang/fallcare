"""probe_aidemo.py —— 看板载 aidemo 库提供哪些现成后处理。

person_keypoint_detect.py 里一行就搞定了：
    aidemo.person_kp_postprocess(results[0], [h,w], model_input_size, conf, nms)
返回 res[0]=框列表、res[1]=关键点数组。

如果人脸检测/识别也有对应的 *_postprocess，那今晚这条链就有戏；
如果只有姿态有，人脸就得自己解 9 个输出头，工作量翻倍。
"""

import aidemo

names = [a for a in dir(aidemo) if not a.startswith("_")]
print("aidemo 共 %d 个接口" % len(names))

# 只打印跟人/脸相关的，其余的没空看
key = [n for n in names if any(k in n.lower() for k in ("face", "person", "kp", "keypoint", "det", "recg", "recog"))]
print("相关接口 %d 个:" % len(key))
for n in key:
    print("  " + n)

print("--- 全部接口 ---")
for n in names:
    print("  " + n)
