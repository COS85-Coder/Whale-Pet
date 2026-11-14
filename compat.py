#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""compat.py —— Windows 控制台 / 重定向的编码兜底。

Windows 上 Python 默认用 GBK 写 stdout / stderr：
  · 打印 ✅ 这类符号会直接抛 UnicodeEncodeError，把脚本打断（测试脚本就踩过）；
  · 日志重定向到文件时，中文会变成一堆乱码。
入口处调用一次 ensure_utf8_console()，把两个流都切成 UTF-8；
errors="replace" 保证再奇怪的字符也只会显示成 �，不会崩。
"""

from __future__ import annotations

import sys


def ensure_utf8_console() -> None:
    """把 stdout / stderr 尽量切到 UTF-8（不支持 reconfigure 的环境直接跳过）。"""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                       # noqa: BLE001  编码修不好也不能影响主流程
            pass
