# -*- coding: utf-8 -*-
"""四角泛洪抠图：只从四个角落蔓延，禁止全局白阈值。

- 种子：四角像素
- 判定：max(|c - seed|) <= TOL 视为背景（TOL 默认 10）
- 泛洪只沿背景连通区扩散，被轮廓围住的裙内白色不会被删
"""
import os
import sys
from collections import deque
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = HERE
OUT_DIR = os.path.join(os.path.dirname(HERE), "poses_alpha")
TOL = 10

FILES = [
    "01-三分侧站.png",
    "02-走路左腿在前.png",
    "03-走路右腿在前.png",
    "04-背面站姿.png",
]


def flood_alpha(im, tol=TOL):
    w, h = im.size
    px = im.convert("RGB").load()
    alpha = [[255] * w for _ in range(h)]
    seen = [[False] * w for _ in range(h)]

    corners = [(0, 0, px[0, 0]), (w - 1, 0, px[w - 1, 0]), (0, h - 1, px[0, h - 1]), (w - 1, h - 1, px[w - 1, h - 1])]

    def close(c, s):
        return abs(c[0] - s[0]) <= tol and abs(c[1] - s[1]) <= tol and abs(c[2] - s[2]) <= tol

    dq = deque()
    for x, y, seed in corners:
        if not seen[y][x] and close(px[x, y], seed):
            seen[y][x] = True
            dq.append((x, y, seed))

    filled = 0
    while dq:
        x, y, seed = dq.popleft()
        alpha[y][x] = 0
        filled += 1
        for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if 0 <= nx < w and 0 <= ny < h and not seen[ny][nx] and close(px[nx, ny], seed):
                seen[ny][nx] = True
                dq.append((nx, ny, seed))
    return alpha, filled


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    for name in FILES:
        src = os.path.join(SRC_DIR, name)
        im = Image.open(src).convert("RGB")
        alpha, filled = flood_alpha(im)
        out = im.convert("RGBA")
        w, h = out.size
        ap = out.load()
        for y in range(h):
            for x in range(w):
                a = alpha[y][x]
                if a == 0:
                    ap[x, y] = (0, 0, 0, 0)
        dst = os.path.join(OUT_DIR, name)
        out.save(dst, optimize=True)

        # 自检 1：裙子内部采样是否仍不透明
        probe = [(160, 200), (150, 210), (170, 215), (160, 230), (200, 205)]
        samples = [(p, ap[p[0], p[1]]) for p in probe if 0 <= p[0] < w and 0 <= p[1] < h]
        opaque_inside = sum(1 for _, v in samples if v[3] == 255)
        # 自检 2：四角必然透明
        corners = [ap[0, 0][3], ap[w - 1, 0][3], ap[0, h - 1][3], ap[w - 1, h - 1][3]]
        # 自检 3：不透明像素数量（人物面积大致 6~12 万）
        solid = sum(1 for y in range(h) for x in range(w) if ap[x, y][3] == 255)
        print(
            f"{name}: flood_removed={filled} size={(w, h)} corners_alpha={corners} "
            f"dress_probe_opaque={opaque_inside}/{len(samples)} solid_px={solid}"
        )


if __name__ == "__main__":
    main()