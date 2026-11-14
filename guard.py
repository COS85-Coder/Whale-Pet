#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""guard.py —— 安检闸门：不管消息从哪条通道进来，都得先过这一层。

为什么要有这个文件：第四步的过滤逻辑散在 webhook 里，一旦加第二条通道
（腾讯官方 Bot），要么复制一份（两份迟早分叉），要么在 webhook 里写 if/else
（越写越像一锅粥）。抽成 Guard 之后，通道只负责"把数据翻译成 Inbound"，
安检只写一次，测试也只测一次。

四道闸，顺序有讲究：

    ① 白名单    —— 不该理的会话，后面一步都别做
    ② 触发条件  —— 群里没点我名就不开口（省消息额度，也少惹人烦）
    ③ 限流      —— 防刷屏，也防被判定成机器人行为
    ④ 幂等占位  —— 放在最后：被前三条挡掉的消息不该污染幂等表

可重入性：DedupStore 有 SQLite 原子插入 + 线程锁，RateLimiter 有线程锁，
所以 screen() 既能在事件循环里调，也能在线程池里调，不会因为并发而重复放行。

重要：幂等键带 provider 前缀（`napcat:group:123:456` vs `official:group:abc:456`），
两条通道的消息 id 命名空间不会撞车。两条通道并存（BOT_PROVIDER=both）时共用
同一个 Guard 实例，这个前缀就是"独立命名空间"的落点。
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
from collections import deque
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

PROVIDERS = ("napcat", "official")


@dataclass(frozen=True)
class Inbound:
    """通道无关的一条"别人发来的消息"。"""

    provider: str                 # napcat | official
    chat_type: str                # group | private
    chat_id: str                  # 群号 / 群 openid / 用户 openid
    user_id: str                  # 发送者 QQ 号 / openid
    message_id: str               # 通道内的消息 id（官方通道同时用作被动回复的 msg_id）
    text: str
    nickname: str = ""
    addressed: bool = True        # 该通道是否已判定"在叫我"（官方群聊事件天然是 @）

    @property
    def history_key(self) -> str:
        return f"{self.provider}:{self.chat_type}:{self.chat_id}"

    @property
    def dedup_key(self) -> str:
        mid = self.message_id
        if not mid:
            # 没有消息 id 时退化成"会话+发送者+文本指纹+分钟桶"：
            # 至少能挡住同一分钟内的重复推送，又不会把正常的两句话误判成重复。
            digest = hashlib.sha1(self.text.encode("utf-8", "replace")).hexdigest()[:10]
            mid = f"{self.user_id}-{digest}-{int(time.time() // 60)}"
        return f"{self.provider}:{self.chat_type}:{self.chat_id}:{mid}"


@dataclass
class Screen:
    allowed: bool
    status: str                   # accepted / ignored / rate_limited / duplicate
    reason: str = ""


# --------------------------------------------------------------------------- #
# 幂等表
# --------------------------------------------------------------------------- #
class DedupStore:
    """记录"这条消息我处理过了没"。

    为什么不是内存 dict：进程重启（uvicorn --reload、崩溃重启）后内存清空，
    积压的重推消息会全部被重新回复一遍。SQLite 落盘才能扛住重启。
    """

    def __init__(self, db_path: Path | str, ttl: float):
        self.db_path = str(db_path)
        self.ttl = ttl
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS seen ("
                " key TEXT PRIMARY KEY, ts REAL NOT NULL)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_seen_ts ON seen(ts)")

    def claim(self, key: str, now: float | None = None) -> bool:
        """原子占位：第一次返回 True，重复返回 False。先占位再干活，宁可不回也不能回两遍。"""
        now = time.time() if now is None else now
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM seen WHERE ts < ?", (now - self.ttl,))
            cur = conn.execute(
                "INSERT OR IGNORE INTO seen(key, ts) VALUES (?, ?)", (key, now)
            )
            return cur.rowcount == 1

    def size(self) -> int:
        with closing(self._connect()) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM seen").fetchone()[0])


# --------------------------------------------------------------------------- #
# 限流：最小间隔 + 每分钟上限
# --------------------------------------------------------------------------- #
class RateLimiter:
    def __init__(self, min_interval: float, max_per_minute: int):
        self.min_interval = max(0.0, min_interval)
        self.max_per_minute = max(1, max_per_minute)
        self._state: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            hits = self._state.setdefault(key, deque())
            while hits and now - hits[0] > 60:
                hits.popleft()
            if len(hits) >= self.max_per_minute:
                return False
            if hits and now - hits[-1] < self.min_interval:
                return False
            hits.append(now)
            # 会话表太大时清掉过期的，防止长期运行内存膨胀
            if len(self._state) > 500:
                for k in [k for k, v in self._state.items() if not v or now - v[-1] > 300]:
                    self._state.pop(k, None)
            return True


# --------------------------------------------------------------------------- #
# 安检
# --------------------------------------------------------------------------- #
@dataclass
class GuardPolicy:
    allowed_groups: set[str] = field(default_factory=set)
    allowed_privates: set[str] = field(default_factory=set)
    group_mode: str = "mention"           # mention | all
    pet_names: tuple[str, ...] = ("鲸娘", "鲸鲸")


class Guard:
    def __init__(self, policy: GuardPolicy, dedup: DedupStore, limiter: RateLimiter):
        self.policy = policy
        self.dedup = dedup
        self.limiter = limiter

    def screen(self, ev: Inbound) -> Screen:
        p = self.policy

        # ① 白名单。留空 = 不限制（调试期），上线必须填。
        if ev.chat_type == "group":
            if p.allowed_groups and ev.chat_id not in p.allowed_groups:
                return Screen(False, "ignored", "group_not_allowed")
        else:
            if p.allowed_privates and ev.chat_id not in p.allowed_privates \
                    and ev.user_id not in p.allowed_privates:
                return Screen(False, "ignored", "private_not_allowed")

        # ② 触发条件。官方通道的群事件本身就是"被 @ 才推"，所以 addressed=True。
        if ev.chat_type == "group" and p.group_mode != "all":
            if not ev.addressed and not any(name in ev.text for name in p.pet_names):
                return Screen(False, "ignored", "not_addressed")

        # ③ 限流：超了就丢，不排队——排队只会在风控眼里变成"延迟的刷屏"
        if not self.limiter.allow(ev.history_key):
            return Screen(False, "rate_limited", "too_frequent")

        # ④ 幂等占位：必须在调模型之前，必须在所有过滤之后
        if not self.dedup.claim(ev.dedup_key):
            return Screen(False, "duplicate", "already_replied")
        return Screen(True, "accepted")
