# -*- coding: utf-8 -*-
"""把 raw_*.png 统一成 320x320、纯白底、脚底对齐的四姿态帧。

规则：
- 以四张图共有的最大身高做统一缩放（不做逐帧归一，避免走路帧被放大变胖）
- 裁剪人物包围盒后整帧缩放到 320 画布
- 脚底压在 y = 310（下方留 9px），水平按包围盒居中
- 量化到 32 色，与 pet.png 的配色质感一致
"""
import os
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
CANVAS = 320
FOOT_Y = 310
COLORS = 32
THRESH = 244

SRC = [
    ("raw_a-3q.png", "01-三分侧站.png"),
    ("raw_b-walk-left.png", "02-走路左腿在前.png"),
    ("raw_c-walk-right.png", "03-走路右腿在前.png"),
    ("raw_d-back.png", "04-背面站姿.png"),
]


def bbox(im):
    w, h = im.size
    px = im.load()
    minx, miny, maxx, maxy = w, h, -1, -1
    for y in range(h):
        for x in range(w):
            r, g, b = px[x, y]
            if r < THRESH or g < THRESH or b < THRESH:
                if x < minx:
                    minx = x
                if x > maxx:
                    maxx = x
                if y < miny:
                    miny = y
                if y > maxy:
                    maxy = y
    return minx, miny, maxx, maxy


def load(name):
    im = Image.open(os.path.join(HERE, name)).convert("RGB")
    return im, bbox(im)


boxes = {}
for raw, _ in SRC:
    _, bb = load(raw)
    boxes[raw] = bb

max_h = max(bb[3] - bb[1] + 1 for bb in boxes.values())
scale = (FOOT_Y - 10) / max_h  # 最高的人物头顶留 10px

report = []
for raw, out in SRC:
    im, (minx, miny, maxx, maxy) = load(raw)
    fig = im.crop((minx, miny, maxx + 1, maxy + 1))
    tw = max(1, round(fig.width * scale))
    th = max(1, round(fig.height * scale))
    fig = fig.resize((tw, th), Image.LANCZOS)
    fig = fig.quantize(colors=COLORS, method=Image.MEDIANCUT, dither=Image.NONE).convert("RGB")

    canvas = Image.new("RGB", (CANVAS, CANVAS), (255, 255, 255))
    x = (CANVAS - tw) // 2
    y = FOOT_Y - th
    canvas.paste(fig, (x, y))
    canvas.save(os.path.join(HERE, out), optimize=True)

    # 复核成片
    px = canvas.load()
    corners = [px[0, 0], px[CANVAS - 1, 0], px[0, CANVAS - 1], px[CANVAS - 1, CANVAS - 1]]
    ys = [yy for yy in range(CANVAS) if any(sum(px[xx, yy]) < THRESH * 3 for xx in range(CANVAS))]
    xs = [xx for xx in range(CANVAS) if any(sum(px[xx, yy]) < THRESH * 3 for yy in range(CANVAS))]
    report.append(
        dict(
            out=out,
            size=canvas.size,
            fig_h=th,
            fig_w=tw,
            foot_y=max(ys),
            top_y=min(ys),
            cx=(min(xs) + max(xs)) // 2,
            corners_white=all(c == (255, 255, 255) for c in corners),
        )
    )

for r in report:
    print(r)

# 四联预览
sheet = Image.new("RGB", (CANVAS * 4, CANVAS), (255, 255, 255))
for i, (_, out) in enumerate(SRC):
    sheet.paste(Image.open(os.path.join(HERE, out)).convert("RGB"), (i * CANVAS, 0))
sheet.save(os.path.join(HERE, "poses-preview.png"))
print("preview", sheet.size)