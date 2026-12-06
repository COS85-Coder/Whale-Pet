# -*- coding: utf-8 -*-
"""拼 pet-walk.png / pet-turn.png，并按「支撑脚中心」对齐侧面帧。

对齐规则：
1. 取画面下部的深蓝色鞋子像素团（连通分量）
2. 支撑脚 = 最贴地的那只（bottom y 最大）；两脚同时贴地（差 <= 2px）时取两脚质心加权中点
3. 把支撑脚中心平移到单元格 x = 160，垂直方向不动（脚底 y 不变）
4. 平移量做越界钳制，保证 320 单元格不被裁切；残余偏差记录在报告里
"""
import json
import os
from collections import deque
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ALPHA_DIR = os.path.join(HERE, "poses_alpha")
CELL = 320
# 支撑脚统一落到这个 x。取 162.6 而不是 160，是因为 02/03 两张走路帧的长发已经贴到
# 画布左边界 66px，再往左平移会裁掉发梢；162.6 是所有帧都能落到位、且不裁切的公共值。
TARGET_X = 162.6

SHOE_MAX_LUMA = 110
SHOE_MIN_PIXELS = 40
# 两脚高低差 <= 1px 才算同时着地；02 帧两脚差 2px，必须认定前脚为支撑脚
GROUND_TIE = 1


def shoe_components(im):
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
                    out.append(
                        dict(n=len(pts), x0=min(xs), x1=max(xs), y0=min(ys), y1=max(ys), cx=sum(xs) / len(pts))
                    )
    return [c for c in out if c["y1"] > 250]


def anchor_x(im):
    shoes = shoe_components(im)
    if not shoes:
        bb = im.split()[3].getbbox()
        return (bb[0] + bb[2]) / 2, "bbox-fallback", []
    top_bottom = max(s["y1"] for s in shoes)
    grounded = [s for s in shoes if top_bottom - s["y1"] <= GROUND_TIE]
    if len(grounded) > 1:
        total = sum(s["n"] for s in grounded)
        x = sum(s["cx"] * s["n"] for s in grounded) / total
        return x, "both-feet", grounded
    return grounded[0]["cx"], "support-foot", grounded


def place(im, shift):
    w, h = im.size
    canvas = Image.new("RGBA", (CELL, CELL), (0, 0, 0, 0))
    canvas.paste(im, (int(round(shift)), 0), im)
    return canvas


def prep(path):
    im = Image.open(path).convert("RGBA")
    a, mode, shoes = anchor_x(im)
    bbox = im.split()[3].getbbox()
    lo = -bbox[0]
    hi = (CELL - 1) - bbox[2]
    shift = TARGET_X - a
    clamped = max(lo, min(hi, shift))
    out = place(im, clamped)
    final_anchor, _, _ = anchor_x(out)
    return out, dict(
        src=os.path.basename(path),
        anchor_before=round(a, 1),
        anchor_mode=mode,
        shift=round(clamped, 1),
        shift_clamped=round(clamped - shift, 1),
        anchor_after=round(final_anchor, 1),
        clip_guard=(round(lo, 1), round(hi, 1)),
        shoes=[(round(s["cx"], 1), s["y1"]) for s in shoes],
    )


def build_cell_images():
    walk_src = ["02-走路左腿在前.png", "01-三分侧站.png", "03-走路右腿在前.png", "01-三分侧站.png"]
    turn_src = ["__idle0__", "01-三分侧站.png"]

    cache = {}
    report = []

    def cell(name):
        if name in cache:
            return cache[name]
        if name == "__idle0__":
            sheet = Image.open(os.path.join(HERE, "pet.png")).convert("RGBA")
            img = sheet.crop((0, 0, CELL, CELL))
            shift_info = None
        else:
            img, shift_info = prep(os.path.join(ALPHA_DIR, name))
        cache[name] = img
        return img

    for name in set(walk_src + turn_src):
        if name == "__idle0__":
            img, info = prep_source_idle()
        else:
            img, info = prep(os.path.join(ALPHA_DIR, name))
        cache[name] = img
        report.append(info)
    return walk_src, turn_src, cache, report


def prep_source_idle():
    sheet = Image.open(os.path.join(HERE, "pet.png")).convert("RGBA")
    img = sheet.crop((0, 0, CELL, CELL))
    a, mode, shoes = anchor_x(img)
    bbox = img.split()[3].getbbox()
    lo = -bbox[0]
    hi = (CELL - 1) - bbox[2]
    shift = TARGET_X - a
    clamped = max(lo, min(hi, shift))
    out = place(img, clamped)
    fa, _, _ = anchor_x(out)
    return out, dict(
        src="pet.png#idle0",
        anchor_before=round(a, 1),
        anchor_mode=mode,
        shift=round(clamped, 1),
        anchor_after=round(fa, 1),
        clip_guard=(round(lo, 1), round(hi, 1)),
        shoes=[(round(s["cx"], 1), s["y1"]) for s in shoes],
    )


def make_sheet(names, cells, out_name, anim_key, prefixes):
    sheet = Image.new("RGBA", (CELL * len(names), CELL), (0, 0, 0, 0))
    for i, n in enumerate(names):
        sheet.paste(cells[n], (i * CELL, 0))
    sheet.save(os.path.join(HERE, out_name), optimize=True)

    frames = {}
    for i, n in enumerate(names):
        key = f"{prefixes}{i}"
        frames[key] = {
            "frame": {"x": i * CELL, "y": 0, "w": CELL, "h": CELL},
            "rotated": False,
            "trimmed": False,
            "spriteSourceSize": {"x": 0, "y": 0, "w": CELL, "h": CELL},
            "sourceSize": {"w": CELL, "h": CELL},
        }
    data = {
        "frames": frames,
        "animations": {anim_key: [f"{prefixes}{i}" for i in range(len(names))]},
        "meta": {
            "image": out_name,
            "size": {"w": CELL * len(names), "h": CELL},
            "scale": "1",
            "format": "RGBA8888",
            "frameTags": [{"name": anim_key, "from": 0, "to": len(names) - 1, "direction": "forward"}],
        },
    }
    json_path = os.path.join(HERE, out_name.replace(".png", ".json"))
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return sheet, json_path


def main():
    walk_src, turn_src, cells, report = build_cell_images()

    make_sheet(walk_src, cells, "pet-walk.png", "walk", "w")
    make_sheet(turn_src, cells, "pet-turn.png", "turn", "t")

    print("== 对齐报告 ==")
    for r in report:
        print(r)

    # 复核：两张表每格的支撑脚中心
    for fname, n in (("pet-walk.png", 4), ("pet-turn.png", 2)):
        sheet = Image.open(os.path.join(HERE, fname)).convert("RGBA")
        anchors = []
        for i in range(n):
            c = sheet.crop((i * CELL, 0, (i + 1) * CELL, CELL))
            a, mode, shoes = anchor_x(c)
            anchors.append((i, round(a, 1), mode, shoes[0]["y1"] if shoes else None))
        print(fname, sheet.size, anchors)


if __name__ == "__main__":
    main()