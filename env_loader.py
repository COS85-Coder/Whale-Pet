#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""env_loader.py —— 全项目唯一的 .env 读取入口。

为什么不用 load_dotenv(override=False) 就完事：
它看到同名环境变量就整条跳过。系统里只要残留一个空的 `LLM_API_KEY`（或者
你在别的终端里 set 过），`.env` 里填的 Key 就永远读不进来，表现就是
"明明填了 Key，网页却说没读到"——这坑我们踩过一次，所以自己写。

规则：
  环境变量缺失 或 值为空白  → 用 .env 的值补上
  环境变量已是非空值（命令行临时覆盖）→ 尊重它，不覆盖

同时记录每个值是从哪个文件补进来的，方便启动日志说清楚"Key 从哪来的"。
"""
from __future__ import annotations

import sys

import os
from pathlib import Path

from dotenv import dotenv_values

# 项目根目录：按本文件位置定位，跟启动时的工作目录无关
_APP_DIR = Path(
    (os.environ.get("PET_ROOT") or "").strip()
    or os.path.dirname(os.path.abspath(
        sys.executable if getattr(sys, "frozen", False) else __file__
    ))
)
# 冻结成 exe（PyInstaller）后，__file__ 指向临时解包目录，配置和网页都在 exe 旁边，
# 所以统一按"exe 所在目录"找文件；直接跑 .py 时就是本文件所在目录。
BASE_DIR = _APP_DIR

# key -> 实际补入的来源文件（用于诊断日志，不含值本身）
FILLED_FROM: dict[str, str] = {}


def candidate_files() -> list[Path]:
    """按优先级列出候选 .env：项目目录优先，其次当前工作目录。"""
    return [BASE_DIR / ".env", Path.cwd() / ".env"]


def load_env(reload: bool = False) -> list[str]:
    """把 .env 里"环境变量里还没有或为空"的键补进去，返回读过的文件列表。

    reload=True 时，凡是从 .env 补进来的键都跟着文件走（改了 .env 不重启也能生效）；
    系统环境变量给的键（非空）永远不动。
    """
    used: list[str] = []
    # 测试用开关：PET_SKIP_DOTENV=1 时不读 .env，保证测试结果跟本机配置无关
    if os.environ.get("PET_SKIP_DOTENV") == "1":
        return used
    for path in candidate_files():
        if not path.is_file():
            continue
        try:
            values = dotenv_values(path)
        except OSError:
            continue            # 读不动就跳过，不影响启动
        for key, value in values.items():
            if value is None:
                continue
            current = os.environ.get(key)
            if reload and key in FILLED_FROM:
                os.environ[key] = value
            elif current is None or not current.strip():
                os.environ[key] = value
            else:
                continue
            FILLED_FROM[key] = str(path)
        if str(path) not in used:
            used.append(str(path))
    return used


def source_of(key: str) -> str:
    """这个变量是从哪来的：.env 路径，或"系统环境变量"。"""
    return FILLED_FROM.get(key, "系统环境变量")
