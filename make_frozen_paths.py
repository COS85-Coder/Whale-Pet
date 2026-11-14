# -*- coding: utf-8 -*-
"""把 BASE_DIR 改成"冻结成 exe 时用 exe 所在目录"，让 PyInstaller 版能读到
index.html / static / .env / PERSONA_LOAD.txt 这些放在 exe 旁边的文件。

替换规则：`XXX = Path(__file__).resolve().parent` → 带 _APP_DIR 的同义式。
_APP_DIR 定义直接内联（避免为一句话新增模块、也避免 import 顺序问题）。
"""

import io
import re
import sys

INLINE = (
    '_APP_DIR = Path(os.path.dirname(os.path.abspath('
    'sys.executable if getattr(sys, "frozen", False) else __file__)))\n'
    '# 冻结成 exe（PyInstaller）后，__file__ 指向临时解包目录，配置和网页都在 exe 旁边，\n'
    '# 所以统一按"exe 所在目录"找文件；直接跑 .py 时就是本文件所在目录。\n'
)

TARGETS = [
    "api_bridge.py",
    "env_loader.py",
    "frontend_routes.py",
    "llm_client.py",
    "main.py",
    "settings_api.py",
]

PAT = re.compile(r"^BASE_DIR = Path\(__file__\)\.resolve\(\)\.parent$", re.M)


def ensure_imports(src: str) -> str:
    """确保有 import os / sys。"""
    head = src.splitlines()[:40]
    if not any(l.strip() in ("import os", "import os, sys") for l in head):
        # 在第一个 import 前插入
        m = re.search(r"^(import |from )", src, re.M)
        if not m:
            sys.exit("no import block")
        src = src[: m.start()] + "import os\n" + src[m.start():]
    if not any(l.strip() in ("import sys", "import os, sys") for l in src.splitlines()[:40]):
        m = re.search(r"^(import |from )", src, re.M)
        src = src[: m.start()] + "import sys\n" + src[m.start():]
    return src


def main():
    changed = []
    for name in TARGETS:
        src = io.open(name, encoding="utf-8").read()
        if "_APP_DIR = Path(" in src:
            continue
        if not PAT.search(src):
            print("skip (pattern not found):", name)
            continue
        src = ensure_imports(src)
        src = PAT.sub(INLINE + "BASE_DIR = _APP_DIR", src, count=1)
        io.open(name, "w", encoding="utf-8", newline="\n").write(src)
        changed.append(name)
    print("patched:", ", ".join(changed) if changed else "(none)")


if __name__ == "__main__":
    main()
