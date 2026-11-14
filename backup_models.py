#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把私有 Live2D 模型加密打包成 .7z（AES-256，文件名也加密）。

背景：`static/models/` 是一个指向 D:\\deepseek-harness\\pet-models-private 的目录交接点，
项目目录里已经没有模型真身了。这个脚本负责"发布封存"那一层保险：
把私有目录整体压成一个带密码的 7z，放到你指定的安全位置。

用法：
    python backup_models.py                     # 交互输入密码，输出到默认位置
    python backup_models.py --out E:\\备份\\鲸娘.7z
    set PET_MODELS_BACKUP_PASSWORD=xxx && python backup_models.py   # 走环境变量（自动化用）

密码不会写进脚本、不会写进日志。忘了密码就打不开了，请自己存好。
"""

import argparse
import getpass
import os
import secrets
import sys
import time
from pathlib import Path

try:
    import py7zr
except ImportError:                      # pragma: no cover
    print("缺少 py7zr：先跑 pip install py7zr", file=sys.stderr)
    raise SystemExit(1)

BASE_DIR = Path(__file__).resolve().parent


def _default_src() -> Path:
    """按优先级猜模型目录：
    1. 环境变量 PET_MODELS_DIR（推荐：模型放在项目外时用这个）
    2. <项目>/static/models（如果它是指向私人目录的交接点，会解析到真实位置）
    3. <项目>/pet-models-private（把模型直接放项目里时）
    """
    env = (os.environ.get("PET_MODELS_DIR") or "").strip()
    if env:
        return Path(env)
    for cand in (BASE_DIR / "static" / "models", BASE_DIR / "pet-models-private"):
        try:
            if cand.exists():
                return cand.resolve()
        except OSError:
            continue
    return BASE_DIR / "static" / "models"


DEFAULT_SRC = _default_src()
# 备份产物默认放在项目根目录下的 backups/，可以用 --out 指定。
DEFAULT_OUT_DIR = BASE_DIR / "backups"


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} GB"


def dir_size(path: Path) -> tuple[int, int]:
    total = 0
    count = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
                count += 1
            except OSError:
                pass
    return total, count


def ask_password() -> str:
    env = os.environ.get("PET_MODELS_BACKUP_PASSWORD")
    if env:
        return env
    pwd = getpass.getpass("给备份设一个密码（输入不回显）：")
    if len(pwd) < 8:
        print("密码太短了，至少 8 位。", file=sys.stderr)
        raise SystemExit(2)
    again = getpass.getpass("再输一遍：")
    if pwd != again:
        print("两次不一致，重来。", file=sys.stderr)
        raise SystemExit(2)
    return pwd


def main() -> int:
    ap = argparse.ArgumentParser(description="加密备份私有 Live2D 模型")
    ap.add_argument("--src", default=str(DEFAULT_SRC), help="模型目录（默认 <项目>/pet-models-private，可用 PET_MODELS_DIR 覆盖）")
    ap.add_argument("--out", default="", help="输出 .7z 路径")
    ap.add_argument("--suggest", action="store_true", help="只生成一个强密码建议，不做备份")
    args = ap.parse_args()

    if args.suggest:
        print("建议密码（自己抄走，别留在终端历史里）：", secrets.token_urlsafe(18))
        return 0

    src = Path(args.src)
    if not src.is_dir():
        print(f"模型目录不存在：{src}", file=sys.stderr)
        return 1

    out = Path(args.out) if args.out else DEFAULT_OUT_DIR / f"鲸娘模型_加密备份_{time.strftime('%Y%m%d')}.7z"
    out.parent.mkdir(parents=True, exist_ok=True)

    size, count = dir_size(src)
    print(f"源目录：{src}")
    print(f"        {count} 个文件，{human(size)}")
    print(f"输出：  {out}")

    pwd = ask_password()

    t0 = time.time()
    with py7zr.SevenZipFile(out, "w", password=pwd, header_encryption=True) as z:
        z.writeall(str(src), arcname=src.name)
    cost = time.time() - t0

    print(f"完成：{human(out.stat().st_size)}，耗时 {cost:.1f}s")

    # 自检：带密码能读、不带密码读不了
    with py7zr.SevenZipFile(out, "r", password=pwd) as z:
        names = z.getnames()
    print(f"自检：带密码可读，{len(names)} 项")

    try:
        with py7zr.SevenZipFile(out, "r") as z:
            z.getnames()
        print("⚠️ 警告：不带密码也能读，加密可能没生效！", file=sys.stderr)
        return 3
    except Exception:
        print("自检：不带密码打不开 ✓")

    print("密码请自己记好——丢了就解不开了，没有后门。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
