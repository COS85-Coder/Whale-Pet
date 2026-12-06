# -*- coding: utf-8 -*-
"""
把整身像素立绘转成桌宠帧表（扩展画布版）
------------------------------------------------------------
输入：--src 指的 png（要求带透明背景，整身立绘）
输出：
  static/pixel/pet.png    4 帧 × 320×320 横向拼接（1280×320）
  static/pixel/pet.json   PIXI spritesheet 帧表

处理步骤：按 alpha 裁到人物外框 → 等比缩到画布内的高度 → 颜色量化（去噪，
保留原画配色）→ 4 帧上下浮动 ±2px（只有位移，不重绘任何画面内容）。

用法：
  python static/pixel/make_pet_from_image.py --src static/pixel/pet-source.png
  python static/pixel/make_pet_from_image.py --src xxx.png --filter box --colors 32
"""

import argparse
import json
import os

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))

CANVAS = 320          # 单帧画布边长
ART_H = 306           # 人物在画布里的高度（留出上下浮动余量）
BASE_Y = 314          # 人物底边对齐的 y
FRAMES = 4
BOBS = [0, -2, 0, 2]  # 逐帧上下浮动（像素，画布坐标系）
ALPHA_CUT = 110       # alpha 二值化阈值，去掉边缘半透明毛边

FILTERS = {
    "lanczos": Image.LANCZOS,
    "box": Image.BOX,
    "nearest": Image.NEAREST,
    "bilinear": Image.BILINEAR,
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, help="整身立绘 png 路径")
    ap.add_argument("--canvas", type=int, default=CANVAS)
    ap.add_argument("--art-h", type=int, default=ART_H)
    ap.add_argument("--base-y", type=int, default=BASE_Y)
    ap.add_argument("--filter", default="box", choices=sorted(FILTERS))
    ap.add_argument("--colors", type=int, default=32)
    ap.add_argument("--out-dir", default=HERE)
    args = ap.parse_args()

    canvas, art_h, base_y = args.canvas, args.art_h, args.base_y

    src = Image.open(args.src).convert("RGBA")
    bbox = src.getchannel("A").getbbox()
    if not bbox:
        raise SystemExit("图里没有不透明像素，检查一下源文件")
    art = src.crop(bbox)
    print("origin %s, bbox %s -> %s" % (src.size, bbox, art.size))

    # 等比缩放到 art_h 高（太宽就先按宽收）
    scale = art_h / art.size[1]
    w = max(1, round(art.size[0] * scale))
    h = art_h
    if w > canvas - 8:
        w = canvas - 8
        scale = w / art.size[0]
        h = max(1, round(art.size[1] * scale))
    art = art.resize((w, h), FILTERS[args.filter])

    # 去噪：颜色量化 + alpha 二值化（保留形状，不留半透明毛边）
    alpha = art.getchannel("A").point(lambda v: 255 if v >= ALPHA_CUT else 0)
    rgb = art.convert("RGB").quantize(colors=args.colors, method=Image.MEDIANCUT).convert("RGB")
    art = rgb.convert("RGBA")
    art.putalpha(alpha)
    print("scaled to %s (filter=%s, colors=%d)" % (art.size, args.filter, args.colors))

    x = (canvas - w) // 2
    top = base_y - h

    sheet = Image.new("RGBA", (canvas * FRAMES, canvas), (0, 0, 0, 0))
    for i, bob in enumerate(BOBS):
        frame = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
        frame.alpha_composite(art, (x, top + bob))
        sheet.paste(frame, (i * canvas, 0))

    png_path = os.path.join(args.out_dir, "pet.png")
    sheet.save(png_path)
    print("wrote %s %s" % (png_path, sheet.size))

    data = {
        "frames": {
            "pet-%d.png" % i: {
                "frame": {"x": i * canvas, "y": 0, "w": canvas, "h": canvas},
                "rotated": False,
                "trimmed": False,
                "spriteSourceSize": {"x": 0, "y": 0, "w": canvas, "h": canvas},
                "sourceSize": {"w": canvas, "h": canvas},
            }
            for i in range(FRAMES)
        },
        "animations": {"idle": ["pet-%d.png" % i for i in range(FRAMES)]},
        "meta": {
            "app": "make_pet_from_image.py",
            "version": "1.0",
            "image": "pet.png",
            "format": "RGBA8888",
            "size": {"w": canvas * FRAMES, "h": canvas},
            "scale": "1",
            "frameTags": [{"name": "idle", "from": 0, "to": FRAMES - 1,
                           "direction": "forward"}],
        },
    }
    json_path = os.path.join(args.out_dir, "pet.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print("wrote %s %d" % (json_path, os.path.getsize(json_path)))


if __name__ == "__main__":
    main()