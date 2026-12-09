# -*- coding: utf-8 -*-
"""
把 AI 生成的「躺姿 / 打哈欠 / 被子」三张高清像素图，处理成和 pet.png 同一套配色、
同一颗像素颗粒大小的游戏素材。
--------------------------------------------------------------
和 make_pet_from_image.py 走的是同一套处理链：
  按 alpha 裁外框 → BOX 重采样 → alpha 二值化(110) → 装进画布
唯一的区别：颜色量化不各自跑 MEDIANCUT（那样每张图会跑出自己的一套 32 色，
放在一起就不像同一只角色），改成"映射到 pet.png 自己的那 32 色调色板"。

被子例外：它是布，不是角色皮肤，映射到角色 32 色会被压成和裙子一样的白，
看不出起伏。所以被子用自己的 32 色 MEDIANCUT，保住那层淡蓝。

输出：
  static/pixel/sleep-lie.png    躺姿，宽 180（3/4 侧躺，随床的透视缩短）
  static/pixel/sleep-quilt.png  被子，宽 172（带厚度边缘 / 随身体起伏 / 床沿垂坠）
  static/pixel/pet-yawn.png     打哈欠，320×320 单帧，脚底对齐 BASE_Y=314（与 idle 同基线）

用法：
  python static/pixel/build_sleep.py
  python static/pixel/build_sleep.py --lie <src.png> --quilt <src.png> --yawn <src.png>
"""

import argparse
import os

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))

CANVAS = 320        # 与 pet.png 单帧同尺寸
ART_H = 306         # 站姿人物高度（同 make_pet_from_image.py）
BASE_Y = 314        # 站姿脚底（同 make_pet_from_image.py）
LIE_W = 180         # 躺姿设计宽度（3/4 侧躺，按床的透视缩短；床 330 宽，人别把床压小了）
QUILT_W = 172       # 被子设计宽度（比躺姿等比再宽 3%，让右端搭到床尾、别悬空）
ALPHA_CUT = 110     # alpha 二值化阈值，同 make_pet_from_image.py
PALETTE_COLORS = 32


def own_palette(src_path):
    """被子用：从图自身取 32 色，保住淡蓝的层次。"""
    src = Image.open(src_path).convert("RGBA")
    bbox = src.getchannel("A").getbbox()
    art = src.crop(bbox) if bbox else src
    rgb = Image.new("RGB", art.size, (255, 255, 255))
    rgb.paste(art, (0, 0), art)
    q = rgb.quantize(colors=PALETTE_COLORS, method=Image.MEDIANCUT)
    print("palette from %s -> %d colors" % (os.path.basename(src_path), len(q.getcolors() or [])))
    return q


def sprite_palette(pet_path):
    """取 pet.png 第 0 帧的 32 色调色板，作为全套素材的公共配色。"""
    sheet = Image.open(pet_path).convert("RGBA")
    frame = sheet.crop((0, 0, CANVAS, CANVAS))
    rgb = Image.new("RGB", frame.size, (255, 255, 255))
    rgb.paste(frame, (0, 0), frame)                       # 透明处垫白，避免黑边进调色板
    q = rgb.quantize(colors=PALETTE_COLORS, method=Image.MEDIANCUT)
    print("palette from %s -> %d colors" % (os.path.basename(pet_path), len(q.getcolors() or [])))
    return q


def prep(src_path, palette, target_w=None, target_h=None):
    """裁框 → 等比缩放 → 映射到公共调色板 → alpha 二值化。"""
    src = Image.open(src_path).convert("RGBA")
    bbox = src.getchannel("A").getbbox()
    if not bbox:
        raise SystemExit("没有不透明像素：%s" % src_path)
    art = src.crop(bbox)
    if target_w:
        h = max(1, round(art.size[1] * (target_w / art.size[0])))
        size = (target_w, h)
    else:
        w = max(1, round(art.size[0] * (target_h / art.size[1])))
        size = (w, target_h)
    art = art.resize(size, Image.BOX)

    alpha = art.getchannel("A").point(lambda v: 255 if v >= ALPHA_CUT else 0)
    rgb = Image.new("RGB", art.size, (255, 255, 255))
    rgb.paste(art, (0, 0), art)                            # 半透明处垫白，量化不吃到黑
    mapped = rgb.quantize(palette=palette, dither=Image.NONE).convert("RGB").convert("RGBA")
    mapped.putalpha(alpha)
    print("  %s  bbox=%s -> %s" % (os.path.basename(src_path), bbox, mapped.size))
    return mapped


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pet", default=os.path.join(HERE, "pet.png"))
    ap.add_argument("--lie", default=os.path.join(HERE, "raw_sleep", "raw-lie.png"))
    ap.add_argument("--quilt", default=os.path.join(HERE, "raw_sleep", "raw-quilt.png"))
    ap.add_argument("--yawn", default=os.path.join(HERE, "raw_sleep", "raw-yawn.png"))
    ap.add_argument("--out-dir", default=HERE)
    args = ap.parse_args()

    palette = sprite_palette(args.pet)

    # 躺姿：宽度锁 180，高度按比例（约 90）
    lie = prep(args.lie, palette, target_w=LIE_W)
    lie_path = os.path.join(args.out_dir, "sleep-lie.png")
    lie.save(lie_path)
    print("wrote %s %s" % (lie_path, lie.size))

    # 被子：宽度锁 172，自己一套 32 色（别映射到角色配色，否则淡蓝全变成裙子的白）
    quilt = prep(args.quilt, own_palette(args.quilt), target_w=QUILT_W)
    quilt_path = os.path.join(args.out_dir, "sleep-quilt.png")
    quilt.save(quilt_path)
    print("wrote %s %s" % (quilt_path, quilt.size))

    # 打哈欠：高度锁 306、脚底对齐 314、水平居中 → 与 idle 同基线，换帧不跳
    yawn = prep(args.yawn, palette, target_h=ART_H)
    frame = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    x = (CANVAS - yawn.size[0]) // 2
    y = BASE_Y - yawn.size[1]
    frame.alpha_composite(yawn, (x, y))
    yawn_path = os.path.join(args.out_dir, "pet-yawn.png")
    frame.save(yawn_path)
    print("wrote %s %s (art at %d,%d)" % (yawn_path, frame.size, x, y))


if __name__ == "__main__":
    main()