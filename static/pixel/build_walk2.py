# -*- coding: utf-8 -*-
"""pet-walk.png 改成 2 帧循环（wA=02 左腿在前，wB=03 右腿在前）。

沿用支撑脚对齐：两帧都按"最贴地那只鞋的中心"平移到 x=162.6，脚底 y 不动。
01 三分侧站不再进走路循环，只给 turn 用。
输出：pet-walk.png 640×320 + pet-walk.json（animations.walk = ["wA","wB"]）
"""
import json
import os
from collections import deque
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ALPHA_DIR = os.path.join(HERE, "poses_alpha")
CELL = 320
TARGET_X = 162.6
SHOE_MAX_LUMA = 110
SHOE_MIN_PIXELS = 40
GROUND_TIE = 1

SRC = [("02-走路左腿在前.png", "wA"), ("03-走路右腿在前.png", "wB")]


def shoes(im):
    w, h = im.size
    px = im.load()
    mask = [[False] * w for _ in range(h)]
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            if a > 128 and (r + g + b) / 3 < SHOE_MAX_LUMA and b >= r:
                mask[y][x] = True
    seen = [[False] * w for _ in range(h)]
    out = []
    for y in range(h):
        for x in range(w):
            if mask[y][x] and not seen[y][x]:
                dq = deque([(x, y)])
                seen[y][x] = True
                pts = []
                while dq:
                    cx, cy = dq.popleft()
                    pts.append((cx, cy))
                    for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                        if 0 <= nx < w and 0 <= ny < h and mask[ny][nx] and not seen[ny][nx]:
                            seen[ny][nx] = True
                            dq.append((nx, ny))
                if len(pts) >= SHOE_MIN_PIXELS:
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    out.append({"n": len(pts), "cx": sum(xs) / len(pts), "y1": max(ys)})
    return [s for s in out if s["y1"] > 250]


def anchor(im):
    ss = shoes(im)
    if not ss:
        bb = im.split()[3].getbbox()
        return (bb[0] + bb[2]) / 2, "bbox"
    bottom = max(s["y1"] for s in ss)
    grounded = [s for s in ss if bottom - s["y1"] <= GROUND_TIE]
    if len(grounded) > 1:
        total = sum(s["n"] for s in grounded)
        return sum(s["cx"] * s["n"] for s in grounded) / total, "both-feet"
    return grounded[0]["cx"], "support-foot"


def main():
    cells = []
    report = []
    for name, key in SRC:
        im = Image.open(os.path.join(ALPHA_DIR, name)).convert("RGBA")
        ax, mode = anchor(im)
        bbox = im.split()[3].getbbox()
        shift = max(-bbox[0], min((CELL - 1) - bbox[2], TARGET_X - ax))
        canvas = Image.new("RGBA", (CELL, CELL), (0, 0, 0, 0))
        canvas.paste(im, (int(round(shift)), 0), im)
        cells.append(canvas)
        na, _ = anchor(canvas)
        report.append({"src": name, "key": key, "mode": mode, "anchor_before": round(ax, 1),
                       "shift": round(shift, 1), "anchor_after": round(na, 1)})

    sheet = Image.new("RGBA", (CELL * len(cells), CELL), (0, 0, 0, 0))
    for i, c in enumerate(cells):
        sheet.paste(c, (i * CELL, 0))
    sheet.save(os.path.join(HERE, "pet-walk.png"), optimize=True)

    frames = {}
    for i, (_, key) in enumerate(SRC):
        frames[key] = {
            "frame": {"x": i * CELL, "y": 0, "w": CELL, "h": CELL},
            "rotated": False,
            "trimmed": False,
            "spriteSourceSize": {"x": 0, "y": 0, "w": CELL, "h": CELL},
            "sourceSize": {"w": CELL, "h": CELL},
        }
    data = {
        "frames": frames,
        "animations": {"walk": [k for _, k in SRC]},
        "meta": {
            "image": "pet-walk.png",
            "size": {"w": CELL * len(SRC), "h": CELL},
            "scale": "1",
            "format": "RGBA8888",
            "frameTags": [{"name": "walk", "from": 0, "to": len(SRC) - 1, "direction": "forward"}],
        },
    }
    with open(os.path.join(HERE, "pet-walk.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    print("== 对齐 ==")
    for r in report:
        print(r)
    print("sheet", sheet.size, "frames", list(frames.keys()))


if __name__ == "__main__":
    main()