#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""privacy.py —— 日志脱敏：QQ 号、密钥、聊天内容一律不进日志。

三个理由，都不是洁癖：

1. 日志会跟着报错被截图、发群、贴 issue。QQ 号一旦出现在 JSON 里被 grep 出来，
   就是一次实打实的隐私泄露。
2. LLM 的 API Key 最容易在异常栈里现形（比如 httpx 把请求头一起打进 repr），
   而异常栈恰恰是最常被截图的部分。
3. 聊天内容是用户的话，不是我的调试素材。我要排查时只需要"多长、是不是同一句"，
   不需要原文——所以给长度 + 哈希前缀，够用且不可逆。

设计取舍：`sanitize_log()` 是"尽量遮"而不是"精确脱敏"。宁可多遮一个数字，
也不放过一个真 QQ 号；时间戳是唯一豁免项（否则日志里的时间全成了 `16983***`，
排查时看不出先后）。
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any

MASK = "***"

# 时间戳豁免窗口（2014 ~ 2052）。落在这里的 10 位数字当作时间，不遮。
_TS_MIN, _TS_MAX = 1_400_000_000, 2_600_000_000

# QQ 号：5~12 位连续数字（前后不能再接数字，避免把更长数字切碎）
_QQ_RE = re.compile(r"(?<!\d)(\d{5,12})(?!\d)")

# 密钥类：按"越具体越先匹配"排序
_KEY_RULES: tuple[tuple[re.Pattern[str], Any], ...] = (
    # OpenAI / DeepSeek 风格：sk-abcd1234...
    (re.compile(r"sk-[A-Za-z0-9_\-]{6,}"),
     lambda m: m.group(0)[:6] + MASK),
    # Authorization: Bearer xxx —— 先整体吃掉，别让下面的通配规则把 "Bearer" 当成密钥
    (re.compile(r"(?i)\b(authorization\s*[:=]\s*)((?:bearer\s+)?)([A-Za-z0-9._\-]{6,})"),
     lambda m: m.group(1) + m.group(2) + m.group(3)[:4] + MASK),
    # 裸的 Bearer xxx
    (re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._\-]{6,})"),
     lambda m: m.group(1) + m.group(2)[:4] + MASK),
    # api_key=xxx / secret: xxx / token=xxx / password=xxx
    (re.compile(r"(?i)\b(api[_-]?key|app[_-]?secret|client[_-]?secret|secret|token|password|passwd)"
                r"(\s*[:=]\s*)([^\s,;\"'）)]{4,})"),
     lambda m: m.group(1) + m.group(2) + m.group(3)[:4] + MASK),
    # 32 位以上的长十六进制（Ed25519 签名 / token / md5 之类）
    (re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32,}(?![0-9a-fA-F])"),
     lambda m: m.group(0)[:8] + MASK),
)


def _mask_digits(match: re.Match[str]) -> str:
    raw = match.group(1)
    if len(raw) == 10:
        try:
            value = int(raw)
        except ValueError:
            value = 0
        if _TS_MIN <= value <= _TS_MAX:      # 时间戳不遮，否则日志没法看
            return raw
    if len(raw) <= 5:
        return raw
    return raw[:5] + MASK                    # 12345*** —— 保留前 5 位方便对账


def sanitize_log(text: Any) -> str:
    """把字符串里的 QQ 号 / 密钥掩掉。任何类型都吃，绝不抛异常。

    >>> sanitize_log("用户 12345678901 用了 sk-abcdef123456")
    '用户 12345*** 用了 sk-abc***'
    """
    try:
        out = text if isinstance(text, str) else str(text)
    except Exception:                        # noqa: BLE001  __str__ 都可能炸
        return "<unprintable>"
    for pattern, repl in _KEY_RULES:
        try:
            out = pattern.sub(repl, out)
        except Exception:                    # noqa: BLE001  正则替换不该让日志挂掉
            continue
    try:
        out = _QQ_RE.sub(_mask_digits, out)
    except Exception:                        # noqa: BLE001
        pass
    return out


def safe_text(text: Any) -> str:
    """聊天内容的日志形态：只留长度和指纹，不留原文。"""
    raw = "" if text is None else str(text)
    if not raw:
        return "[空文本]"
    digest = hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:6]
    return f"[文本 {len(raw)} 字 #{digest}]"


class SafeLogFilter(logging.Filter):
    """挂在 handler 上，把最终格式化后的整行再过一遍脱敏。

    为什么放在 filter 而不是靠每处 log 调用自觉：约定靠人守会漏，
    过滤器靠机器守不会。哪怕以后谁写了 log.info(ev.text)，也出不去。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        # 两种记录要区别对待：
        #  - 带 args 的（典型是 uvicorn 的访问日志 "… %s - \"%s %s %s\" %s"）：
        #    args 必须是元组，格式化器会自己解包，所以我们只脱敏每个字符串参数，
        #    msg 里的占位符一个都不动。
        #  - 不带 args 的：直接把整条消息替换成脱敏后的文本，并把字面量 % 转义成 %%，
        #    否则 Formatter 再执行一次 msg % () 会抛 "not enough values to unpack"。
        try:
            if record.args:
                if isinstance(record.args, dict):
                    record.args = {
                        k: (sanitize_log(v) if isinstance(v, str) else v)
                        for k, v in record.args.items()
                    }
                else:
                    record.args = tuple(
                        sanitize_log(a) if isinstance(a, str) else a for a in record.args
                    )
            else:
                record.msg = sanitize_log(str(record.msg)).replace("%", "%%")
                record.args = ()
        except Exception:                    # noqa: BLE001  脱敏失败也不能拦日志
            return True
        if record.exc_info and not record.exc_text:
            try:
                record.exc_text = sanitize_log(
                    logging.Formatter().formatException(record.exc_info)
                )
            except Exception:                # noqa: BLE001
                record.exc_text = "<traceback 无法格式化>"
        return True


def install_log_sanitizer() -> None:
    """给当前所有 handler 装上脱敏过滤器（含 uvicorn 自己的 handler）。"""
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
        )
    flt = SafeLogFilter()
    seen: set[int] = set()
    for logger in [logging.getLogger()] + [
        obj for obj in logging.Logger.manager.loggerDict.values()
        if isinstance(obj, logging.Logger)
    ]:
        for handler in logger.handlers:
            if id(handler) in seen:
                continue
            seen.add(id(handler))
            if not any(isinstance(f, SafeLogFilter) for f in handler.filters):
                handler.addFilter(flt)


if __name__ == "__main__":
    samples = [
        "用户 12345678901 发来消息",
        "key=sk-abcdef1234567890 过期了",
        "Authorization: Bearer abcdef123456",
        "timestamp 1725442341 mid 7301234567890",
        "签名 87befc99c42c651b3aac0278e71ada338433ae26fcb24307bdc5ad38c1adc2d0",
        "群 100000001 的 openid A1B2C3D4E5F6",
    ]
    for s in samples:
        print(f"{s}\n  -> {sanitize_log(s)}")
    print(safe_text("主人今天怎么不理我"))
