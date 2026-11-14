# -*- coding: utf-8 -*-
"""给两套模型补一个"会呼吸"的 Idle 动作：驱动 ParamBreath / 身体 / 头部，
让物理引擎（头发、尾巴）有输入，人不会僵在原地。

格式要点（Cubism 4 motion3.json）：
  Segments = [t0, v0, 曲线段...]，每段 = [类型, (贝塞尔控制点...), t, v]
  类型：0=Linear 1=Bezier 2=Stepped 3=InverseStepped
  这里用 0（线性）就够，节奏靠关键帧密度。
"""

import io
import json
import os

MODELS = [
    ("static/models/whale_DS", "大肥鱼.model3.json"),
    ("static/models/whale_DS", "c_0120.model3.json"),
]

DUR = 4.0


def curve(param, keys):
    """keys: [(t, v), ...]，第一个必须是 (0, v0)。"""
    seg = [keys[0][0], keys[0][1]]
    for t, v in keys[1:]:
        seg += [0, t, v]      # 0 = Linear
    return {"Target": "Parameter", "Id": param, "Segments": seg}


CURVES = [
    # 呼吸：0 → 1 → 0，四秒一个来回（很轻，只是让胸腔起伏）
    curve("ParamBreath", [(0, 0.0), (2.0, 1.0), (DUR, 0.0)]),
    # 身体左右轻晃
    curve("ParamBodyAngleX", [(0, 0.0), (1.0, 2.5), (2.0, 0.0), (3.0, -2.5), (DUR, 0.0)]),
    # 身体前后（吸气微微后仰）
    curve("ParamBodyAngleY", [(0, 0.0), (2.0, -1.2), (DUR, 0.0)]),
    # 头跟着身体轻轻摆
    curve("ParamAngleX", [(0, 0.0), (1.0, 3.0), (3.0, -3.0), (DUR, 0.0)]),
    curve("ParamAngleY", [(0, 0.0), (2.0, -1.5), (DUR, 0.0)]),
    # 一点点歪头，看起来不那么板正
    curve("ParamAngleZ", [(0, 1.5), (2.0, -1.5), (DUR, 1.5)]),
]


def build():
    total_seg = sum(len(c["Segments"]) - 2 for c in CURVES)
    total_pts = sum(1 + (len(c["Segments"]) - 2) // 3 for c in CURVES)
    return {
        "Version": 3,
        "Meta": {
            "Duration": DUR,
            "Fps": 30.0,
            "Loop": True,
            "AreBeziersRestricted": False,
            "CurveCount": len(CURVES),
            "TotalSegmentCount": total_seg,
            "TotalPointCount": total_pts,
            "UserDataCount": 0,
            "TotalUserDataSize": 0,
        },
        "Curves": CURVES,
    }


def write_motion(model_dir):
    out_dir = os.path.join(model_dir, "Animation")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "Idle_Breath.motion3.json")
    with io.open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(build(), f, ensure_ascii=False, indent=1)
    print("wrote", path)
    return path


def patch_model3(model_dir, name):
    path = os.path.join(model_dir, name)
    data = json.load(io.open(path, encoding="utf-8"))
    motions = data.setdefault("FileReferences", {}).setdefault("Motions", {})

    breath = {"File": "Animation/Idle_Breath.motion3.json",
              "FadeInTime": 0.8, "FadeOutTime": 0.8, "Loop": True}
    old = [m for m in motions.get("Idle", []) if m.get("File") != breath["File"]]
    motions["Idle"] = [breath] + old

    with io.open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print("patched", path, "Idle entries:", [m["File"] for m in motions["Idle"]])


if __name__ == "__main__":
    for d, n in MODELS:
        if not os.path.isdir(d):
            print("skip missing", d)
            continue
        write_motion(d)
        patch_model3(d, n)
