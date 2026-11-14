#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""main.py —— 第五步：双通道（NapCat / 官方 QQ Bot）+ 统一安检 + 日志脱敏。

数据流：

    NapCat ─POST /napcat──┐
   官方 Bot ─POST /official─┴→ 适配器（解析成统一的 Inbound）
                                   ↓
                             Guard.screen()   ← 唯一的安检口
                     ①白名单 ②触发条件 ③限流 ④幂等占位
                                   ↓ 通过
                          立刻 200（不阻塞对端）
                                   ↓ 后台任务
                状态衰减 → 调模型 → 发消息 → 记历史 → 更新数值 → 驱动 VTS

为什么分成"适配器 + Guard"：两条通道的字段名、事件类型、发送接口全不一样，
但"该不该回这条消息"的判断标准必须一模一样。适配器只做翻译，判断只写一遍。

几条刻意的设计（都是踩过坑换来的）：

1. 幂等"先占位再干活"：`claim()` 用 `INSERT OR IGNORE` 原子插入，成功才继续。
   NapCat 超时重推 / 官方平台重试 / 同一条消息被多个消费者拿到，第二次直接跳过。
2. 先 ack 再处理：webhook 里只做校验和占位，几百毫秒内返回 200；
   调模型要几秒，不能让它等（等久了对方会重试，反而制造重复）。
3. 自己是自己：NapCat 的 `post_type != "message"`（挡 message_sent）、
   `user_id == self_id` 一律丢；官方通道的事件只有别人发的，天然没有这一问题。
4. 群聊默认只在被 @ 或叫到名字时开口（PET_GROUP_MODE=mention），
   外加"每会话最小间隔 + 每分钟上限"——QQ 风控最恨的就是高频自动回复。
5. 任何一环挂了都要说话：模型挂了用兜底句子，VTS 挂了只记日志。
6. 发消息用 message 数组而不是 CQ 字符串：文本里出现 "[" 也不会被当成 CQ 码解析。
7. 日志全部过 `privacy.sanitize_log`：QQ 号、密钥掩码，聊天内容只留长度+指纹。

启动：
    uvicorn main:app --host 127.0.0.1 --port 8080
    （或 python main.py，等价）

NapCat 侧：上报地址 http://127.0.0.1:8080/napcat
官方 Bot 侧：回调地址必须公网 HTTPS，端口只允许 80/443/8080/8443

环境变量见 .env.example，代码里没有任何硬编码的密钥 / QQ 号 / 端口。
"""
from __future__ import annotations


import sys
import os

from pathlib import Path

# 必须在 import llm_client 之前：它在 import 时就读 LLM_API_KEY。
# 读 .env 的逻辑统一在 env_loader（环境变量为空也会被 .env 覆盖，
# 不然系统里残留一个空 LLM_API_KEY 就会一直 Mock）。
_APP_DIR = Path(
    (os.environ.get("PET_ROOT") or "").strip()
    or os.path.dirname(os.path.abspath(
        sys.executable if getattr(sys, "frozen", False) else __file__
    ))
)
# 冻结成 exe（PyInstaller）后，__file__ 指向临时解包目录，配置和网页都在 exe 旁边，
# 所以统一按"exe 所在目录"找文件；直接跑 .py 时就是本文件所在目录。
BASE_DIR = _APP_DIR

from env_loader import load_env  # noqa: E402

load_env()

import asyncio
import json
import logging
import os
import re
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Iterable

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

import llm_client
import official_bot
import state_manager
from guard import DedupStore, Guard, GuardPolicy, Inbound, RateLimiter
from privacy import install_log_sanitizer, safe_text, sanitize_log
from vts_controller import VTSController, VTSError, VTSUnavailable, VTSTimeout
from frontend_routes import router as frontend_router
from api_bridge import router as api_router
from settings_api import router as settings_router

log = logging.getLogger("pet")

# Windows 控制台默认 GBK：先切成 UTF-8，避免日志里的中文变乱码、✅ 之类直接崩
from compat import ensure_utf8_console  # noqa: E402

ensure_utf8_console()

# 请求体上限：正常事件几十 KB，超过这个数不是攻击就是配置错了
MAX_BODY_BYTES = 256 * 1024


# --------------------------------------------------------------------------- #
# 配置：全部来自环境变量 / .env
# --------------------------------------------------------------------------- #
def _env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, "1" if default else "0").strip().lower() in ("1", "true", "yes", "on")


def _env_set(name: str) -> set[str]:
    raw = os.environ.get(name, "")
    return {part.strip() for part in re.split(r"[,，\s]+", raw) if part.strip()}


@dataclass
class Config:
    host: str
    port: int
    provider: str              # napcat | official | both
    self_id: str
    napcat_api: str
    napcat_token: str
    webhook_secret: str
    official_app_id: str
    official_app_secret: str
    official_api_base: str
    official_token_url: str
    allowed_groups: set[str]
    allowed_privates: set[str]
    group_mode: str            # mention = 被 @/叫名字才回；all = 群里每条都回
    pet_names: tuple[str, ...]
    min_interval: float        # 同一会话两条回复的最小间隔（秒）
    max_per_minute: int        # 同一会话每分钟最多回几条
    dedup_ttl: float           # 幂等键保留时长（秒）
    dedup_db: Path
    state_db: Path
    fallback_text: str
    vts_enabled: bool
    max_reply_chars: int = 400

    def provider_on(self, name: str) -> bool:
        return self.provider == "both" or self.provider == name


def load_config() -> Config:
    def path(name: str, default: str) -> Path:
        return Path(os.environ.get(name) or Path(__file__).with_name(default))

    names = _env_set("PET_NAMES") or {"鲸娘", "鲸鲸"}
    provider = os.environ.get("BOT_PROVIDER", "napcat").strip().lower()
    if provider not in ("napcat", "official", "both"):
        log.warning("BOT_PROVIDER=%r 不认识，按 napcat 处理", provider)
        provider = "napcat"
    return Config(
        host=os.environ.get("PET_HOST", "127.0.0.1"),
        port=int(os.environ.get("PET_PORT", "8080")),
        provider=provider,
        self_id=str(os.environ.get("PET_SELF_ID", "")).strip(),
        napcat_api=(os.environ.get("NAPCAT_API_BASE", "http://127.0.0.1:3000")).rstrip("/"),
        napcat_token=os.environ.get("NAPCAT_TOKEN", "").strip(),
        webhook_secret=os.environ.get("NAPCAT_WEBHOOK_SECRET", "").strip(),
        official_app_id=os.environ.get("OFFICIAL_APP_ID", "").strip(),
        official_app_secret=os.environ.get("OFFICIAL_APP_SECRET", "").strip(),
        official_api_base=(os.environ.get("OFFICIAL_API_BASE") or official_bot.DEFAULT_API_BASE).rstrip("/"),
        official_token_url=os.environ.get("OFFICIAL_TOKEN_URL") or official_bot.DEFAULT_TOKEN_URL,
        allowed_groups=_env_set("PET_ALLOWED_GROUPS"),
        allowed_privates=_env_set("PET_ALLOWED_PRIVATE"),
        group_mode=os.environ.get("PET_GROUP_MODE", "mention").strip().lower(),
        pet_names=tuple(sorted(names)),
        min_interval=float(os.environ.get("PET_MIN_INTERVAL", "1.5")),
        max_per_minute=int(os.environ.get("PET_MAX_PER_MINUTE", "8")),
        dedup_ttl=float(os.environ.get("PET_IDEMPOTENCY_TTL", "300")),
        dedup_db=path("PET_DEDUP_DB", "pet_seen.db"),
        state_db=path("PET_STATE_DB", "pet_state.db"),
        fallback_text=os.environ.get("PET_FALLBACK_TEXT", "呜……本鲸娘有点头晕，等下再说。"),
        vts_enabled=_env_bool("PET_VTS_ENABLED", True),
    )


cfg = load_config()


# --------------------------------------------------------------------------- #
# 短记忆：每个会话最近 3 轮（只在内存里，重启就忘，正好符合"桌宠"）
# --------------------------------------------------------------------------- #
class HistoryStore:
    def __init__(self, max_turns: int = 3, max_chats: int = 200):
        self.max_turns = max_turns
        self.max_chats = max_chats
        self._data: dict[str, deque[dict[str, str]]] = {}

    def get(self, key: str) -> list[dict[str, str]]:
        return list(self._data.get(key, ()))

    def append(self, key: str, user_text: str, assistant_text: str) -> None:
        buf = self._data.setdefault(key, deque(maxlen=self.max_turns * 2))
        buf.append({"role": "user", "content": user_text[:300]})
        buf.append({"role": "assistant", "content": assistant_text[:300]})
        if len(self._data) > self.max_chats:  # 简单 LRU：丢掉最早插入的会话
            self._data.pop(next(iter(self._data)), None)


# --------------------------------------------------------------------------- #
# NapCat HTTP API 客户端
# --------------------------------------------------------------------------- #
class NapCatError(RuntimeError):
    pass


class NapCatClient:
    def __init__(self, api_base: str, token: str, client: httpx.AsyncClient):
        self.api_base = api_base
        self.token = token
        self.client = client

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    async def send_text(self, chat_type: str, chat_id: str, text: str) -> int | None:
        """发一条纯文本。用 message 数组避免 CQ 码转义问题。返回 message_id（回执）。"""
        endpoint = "send_group_msg" if chat_type == "group" else "send_private_msg"
        id_field = "group_id" if chat_type == "group" else "user_id"
        try:
            chat_id_value: Any = int(chat_id)
        except (TypeError, ValueError):
            chat_id_value = chat_id
        payload = {
            id_field: chat_id_value,
            "message": [{"type": "text", "data": {"text": text}}],
        }
        resp = await self.client.post(
            f"{self.api_base}/{endpoint}", json=payload, headers=self._headers(), timeout=10.0
        )
        try:
            body = resp.json()
        except ValueError as exc:
            raise NapCatError(f"HTTP {resp.status_code} 非 JSON 响应：{resp.text[:120]}") from exc
        if body.get("retcode") != 0 or body.get("status") == "failed":
            raise NapCatError(
                f"{endpoint} 失败 retcode={body.get('retcode')} "
                f"wording={body.get('wording') or body.get('message')}"
            )
        return (body.get("data") or {}).get("message_id")


# --------------------------------------------------------------------------- #
# VTS 驱动：懒连接、断线降级、绝不阻塞回复
# --------------------------------------------------------------------------- #
class AvatarDriver:
    def __init__(self) -> None:
        self._ctrl: VTSController | None = None
        self._lock = threading.Lock()
        self.last_error: str | None = None
        self.last_action: dict | None = None

    def drive(self, emotion: str | None, action: str | None) -> dict | None:
        with self._lock:  # websocket-client 不是线程安全的，串行化
            try:
                if self._ctrl is None or not self._ctrl.authenticated:
                    self._ctrl = VTSController(connect_timeout=1.0, reply_timeout=3.0)
                    self._ctrl.connect()
                    self._ctrl.authenticate(interactive=False)
                out = self._ctrl.execute_action(emotion, action)
                self.last_error = None
                self.last_action = {"emotion": emotion, "action": action, "result": out}
                return out
            except (VTSUnavailable, VTSError, VTSTimeout) as exc:
                self.last_error = str(exc)
                self._ctrl = None  # 下次重新连，别抱着坏连接
                log.warning("VTS 不可用（已降级，不影响聊天）：%s", exc)
                return None

    def status(self) -> dict:
        return {
            "connected": bool(self._ctrl and self._ctrl.authenticated),
            "lastError": self.last_error,
            "lastAction": self.last_action,
        }


# --------------------------------------------------------------------------- #
# NapCat 事件解析（通道相关，只做翻译）
# --------------------------------------------------------------------------- #
_CQ_RE = re.compile(r"\[CQ:[^\]]*\]")


def extract_text(message: Any) -> str:
    """把 OneBot 的 message（数组或 CQ 字符串）变成纯文本，丢掉图片/表情。"""
    if isinstance(message, str):
        return _CQ_RE.sub("", message).strip()
    if isinstance(message, list):
        parts = [
            str(seg.get("data", {}).get("text", ""))
            for seg in message
            if isinstance(seg, dict) and seg.get("type") == "text"
        ]
        return "".join(parts).strip()
    return ""


def is_at_me(message: Any, self_id: str) -> bool:
    if not isinstance(message, list):
        return bool(self_id) and f"[CQ:at,qq={self_id}]" in str(message)
    return any(
        seg.get("type") == "at" and str(seg.get("data", {}).get("qq")) == self_id
        for seg in message
        if isinstance(seg, dict)
    )


def parse_napcat_event(payload: dict, config: Config) -> Inbound | None:
    """只认"别人发来的消息事件"，其余（notice / meta_event / 自己发的）全部 None。"""
    if payload.get("post_type") != "message":
        return None
    if payload.get("message_type") not in ("group", "private"):
        return None

    user_id = str(payload.get("user_id") or "")
    self_id = str(payload.get("self_id") or config.self_id or "")
    if self_id and user_id == self_id:      # 自己发的 → 死循环入口，立刻断
        return None
    if not user_id:
        return None

    message = payload.get("message")
    text = extract_text(message)
    if not text:
        return None                          # 纯图片/表情：不认识，安静跳过

    chat_type = payload["message_type"]
    chat_id = str(payload.get(("group_id" if chat_type == "group" else "user_id")) or user_id)

    return Inbound(
        provider="napcat",
        chat_type=chat_type,
        chat_id=chat_id,
        user_id=user_id,
        message_id=str(payload.get("message_id") or ""),
        text=text[:500],
        nickname=str((payload.get("sender") or {}).get("nickname") or ""),
        addressed=is_at_me(message, self_id) if chat_type == "group" else True,
    )


# --------------------------------------------------------------------------- #
# 状态：这次互动算什么类型（喂饭 / 夸 / 骂 / 玩 / 普通聊天）
# --------------------------------------------------------------------------- #
_INTERACTION_HINTS: tuple[tuple[str, Iterable[str]], ...] = (
    ("feed", ("喂", "吃饭", "吃点什么", "零食", "喝点")),
    ("praise", ("可爱", "好看", "喜欢", "厉害", "棒", "乖", "真聪明")),
    ("scold", ("笨", "滚", "讨厌", "烦人", "闭嘴", "丑")),
    ("play", ("玩", "摸摸", "rua", "抱抱", "陪我")),
)


def detect_interaction(text: str) -> str:
    for name, hints in _INTERACTION_HINTS:
        if any(h in text for h in hints):
            return name
    return "chat"


# --------------------------------------------------------------------------- #
# 应用
# --------------------------------------------------------------------------- #
def create_app(config: Config | None = None) -> FastAPI:
    config = config or cfg
    install_log_sanitizer()

    dedup = DedupStore(config.dedup_db, config.dedup_ttl)
    limiter = RateLimiter(config.min_interval, config.max_per_minute)
    guard = Guard(
        GuardPolicy(
            allowed_groups=config.allowed_groups,
            allowed_privates=config.allowed_privates,
            group_mode=config.group_mode,
            pet_names=config.pet_names,
        ),
        dedup,
        limiter,
    )
    history = HistoryStore()
    avatar = AvatarDriver()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with httpx.AsyncClient() as client:
            app.state.napcat = NapCatClient(config.napcat_api, config.napcat_token, client)
            app.state.official = official_bot.OfficialClient(
                official_bot.OfficialConfig(
                    app_id=config.official_app_id,
                    app_secret=config.official_app_secret,
                    api_base=config.official_api_base,
                    token_url=config.official_token_url,
                ),
                client,
            )
            app.state.avatar = avatar
            llm_client.refresh_config()          # 起动后按磁盘 .env 校正一次
            llm_client.log_startup_mode()        # 明确打印"Key 读到没有、多长、从哪来"
            log.info(
                "鲸娘上线：通道=%s webhook=%s:%s 群模式=%s 白名单(群=%d 私=%d)",
                config.provider, config.host, config.port, config.group_mode,
                len(config.allowed_groups), len(config.allowed_privates),
            )
            if not config.allowed_groups and not config.allowed_privates:
                log.warning("白名单为空：任何群/私聊都能触发。上线前请填 PET_ALLOWED_GROUPS / PET_ALLOWED_PRIVATE")
            if config.provider_on("official") and not config.official_app_secret:
                log.warning("官方通道已启用但缺 OFFICIAL_APP_SECRET：验签必然失败，回调地址也验证不了")
            yield

    app = FastAPI(title="QQ Live2D Pet", version="2.0.0", lifespan=lifespan)
    app.include_router(frontend_router)
    app.include_router(api_router)
    app.include_router(settings_router)

    # ---------------- 发消息：按通道分发 ----------------
    async def deliver(ev: Inbound, text: str) -> str | None:
        if ev.provider == "official":
            return await app.state.official.send_text(
                ev.chat_type, ev.chat_id, text, msg_id=ev.message_id
            )
        return await app.state.napcat.send_text(ev.chat_type, ev.chat_id, text)

    # ---------------- 处理一条消息（后台任务） ----------------
    async def process_event(ev: Inbound) -> None:
        started = time.perf_counter()

        # 1) 状态（读的时候会自动做时间衰减）
        try:
            state = await run_in_threadpool(state_manager.get_state, str(config.state_db))
        except Exception as exc:                      # noqa: BLE001 状态坏了也得聊天
            log.exception("读状态失败，用默认值继续：%s", exc)
            state = dict(state_manager.DEFAULTS)

        # 2) 想怎么回。llm_client 自己保证不抛异常，这里再兜一层
        #    记忆碎片只在私聊注入：群聊里有别人，主人的学校/offer/工资不能外泄
        try:
            result = await run_in_threadpool(
                llm_client.reply_to_message,
                ev.text,
                state,
                history.get(ev.history_key),
                str(config.state_db),
                None,                                  # persona：用文件里的
                ev.chat_type == "private",             # include_memory
            )
        except Exception as exc:                      # noqa: BLE001
            log.exception("模型调用炸了，改用兜底文字：%s", exc)
            result = {"reply": config.fallback_text, "emotion": "sad", "action": "tilt_head"}

        reply = str(result.get("reply") or config.fallback_text).strip()
        reply = reply[: config.max_reply_chars]
        if not reply:
            reply = config.fallback_text

        # 3) 先把话说出去（文字 > 动作，VTS 挂了也不能沉默）
        delivered = False
        for attempt in (1, 2):
            try:
                mid = await deliver(ev, reply)
                delivered = True
                log.info(
                    "已回复 %s %s/%s mid=%s emotion=%s action=%s %.0fms",
                    ev.provider, ev.chat_type, sanitize_log(ev.chat_id), sanitize_log(mid or "-"),
                    result.get("emotion"), result.get("action"),
                    (time.perf_counter() - started) * 1000,
                )
                break
            except Exception as exc:                  # noqa: BLE001
                log.warning("发送失败（第 %d 次）：%s", attempt, exc)
                if attempt == 1:
                    await asyncio.sleep(0.8)

        if not delivered:
            log.error("两次都发不出去，放弃；对方消息 %s", safe_text(ev.text))
            return

        # 4) 记短记忆（只在这些消息真的送出去之后才记）
        history.append(ev.history_key, ev.text, reply)

        # 5) 更新状态数值
        interaction = detect_interaction(ev.text)
        try:
            await run_in_threadpool(
                state_manager.update_state, interaction, db_path=str(config.state_db)
            )
        except Exception as exc:                      # noqa: BLE001
            log.warning("更新状态失败：%s", exc)

        # 6) 动作：情绪 + 动作一起交给 VTS（线程池里跑，阻塞的是线程不是事件循环）
        if config.vts_enabled:
            await run_in_threadpool(
                avatar.drive, result.get("emotion"),
                result.get("vts_action") or result.get("action"),
            )

    # ---------------- 共用的一段：过安检 + 投后台 ----------------
    def accept(ev: Inbound | None, background: BackgroundTasks) -> dict[str, str]:
        if ev is None:
            return {"status": "ignored", "reason": "self_or_non_message"}
        verdict = guard.screen(ev)
        if verdict.status == "rate_limited":
            log.info("限流丢弃：%s/%s", ev.provider, sanitize_log(ev.chat_id))
        elif verdict.status == "duplicate":
            log.info("重复消息丢弃：%s", sanitize_log(ev.dedup_key))
        elif verdict.status == "ignored":
            log.debug("未触发（%s）：%s", verdict.reason, sanitize_log(ev.chat_id))
        if not verdict.allowed:
            out = {"status": verdict.status}
            if verdict.reason:
                out["reason"] = verdict.reason
            return out
        background.add_task(process_event, ev)        # 先 ack，再慢慢回
        return {"status": "accepted"}

    # ---------------- NapCat Webhook ----------------
    @app.post("/napcat")
    async def napcat_webhook(request: Request, background: BackgroundTasks):
        if not config.provider_on("napcat"):
            raise HTTPException(status_code=404)     # 未启用的通道不暴露，也别说为什么

        if config.webhook_secret:
            supplied = (
                request.headers.get("x-webhook-token")
                or (request.headers.get("authorization") or "").removeprefix("Bearer ").strip()
            )
            if supplied != config.webhook_secret:
                log.warning("webhook 校验失败，来源 %s",
                            request.client.host if request.client else "?")
                return JSONResponse({"status": "unauthorized"}, status_code=401)

        try:
            payload = await request.json()
        except Exception:                             # noqa: BLE001
            return JSONResponse({"status": "bad_request"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"status": "bad_request"}, status_code=400)

        return accept(parse_napcat_event(payload, config), background)

    # ---------------- 官方 QQ Bot Webhook ----------------
    @app.post("/official")
    async def official_webhook(request: Request, background: BackgroundTasks):
        if not config.provider_on("official"):
            raise HTTPException(status_code=404)

        raw = await request.body()
        if len(raw) > MAX_BODY_BYTES:
            return JSONResponse({"status": "too_large"}, status_code=413)
        try:
            payload = json.loads(raw)
        except Exception:                             # noqa: BLE001
            return JSONResponse({"status": "bad_request"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"status": "bad_request"}, status_code=400)

        op = payload.get("op")
        signature = request.headers.get(official_bot.SIG_HEADER)
        timestamp = request.headers.get(official_bot.TS_HEADER)

        if op == official_bot.VALIDATION_OP:
            # 回调地址验证：必须回 plain_token + 签名，否则平台保存不了地址。
            # 注意这是"签名预言机"风险点：如果不加约束，别人可以拿任意字符串换签名。
            # 官方的 event_ts 是纯数字、plain_token 是有限长度的字母数字，
            # 所以只放行这个形状——伪造的 JSON body 里必然有 { } :"，签不出来。
            data = payload.get("d") or {}
            plain_token = str(data.get("plain_token") or "")
            event_ts = str(data.get("event_ts") or "")
            if not re.fullmatch(r"[A-Za-z0-9]{1,64}", plain_token) or not re.fullmatch(r"\d{1,20}", event_ts):
                log.warning("回调验证事件格式异常，拒绝")
                return JSONResponse({"status": "bad_request"}, status_code=400)
            return official_bot.build_validation_response(
                config.official_app_secret, plain_token, event_ts
            )

        # 普通事件：验签不过一律 401，且不解析内容
        if not official_bot.verify_signature(
            config.official_app_secret, timestamp or "", raw, signature or ""
        ):
            log.warning("官方通道验签失败，来源 %s",
                        request.client.host if request.client else "?")
            return JSONResponse({"status": "unauthorized"}, status_code=401)

        if op != official_bot.DISPATCH_OP:
            return {"status": "ignored", "reason": "op_not_dispatch"}

        return accept(official_bot.parse_event(payload), background)

    @app.get("/api/status")
    async def api_status():
        """前端启动时轮询的轻量状态接口；不向页面暴露密钥内容。"""
        info = llm_client.diagnose()
        return {
            "ok": True,
            "ready": True,
            "llm_mode": info.get("llm_mode", "mock"),
            "llm_configured": info.get("llm_mode") == "real",
            "llm_hint": info.get("llm_hint", ""),
        }

    @app.get("/healthz")
    async def healthz():
        return {
            "ok": True,
            "provider": config.provider,
            # 健康检查也会被顺手贴到群里/截图里，所以这里同样掩码
            "selfId": sanitize_log(config.self_id) if config.self_id else "",
            "groupMode": config.group_mode,
            "llm": "mock" if not llm_client.API_KEY else llm_client.MODEL,
            "vts": avatar.status(),
            "seenKeys": dedup.size(),
        }


    # ---------------- 主动聊天（前端 1 小时心跳 / 桌宠自己找话说） ----------------
    @app.post("/pet/proactive")
    async def pet_proactive(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """她主动开口：饿了、到点了、或者前端心跳强制叫她一声。

        只返回文本+情绪+动作，发不发由调用方（前端气泡）决定；
        QQ 两条通道不会主动推送（合规），这里只服务本地桌宠。
        """
        body = payload or {}
        force = bool(body.get("force"))
        try:
            state = await run_in_threadpool(state_manager.get_state, str(config.state_db))
        except Exception as exc:                        # noqa: BLE001
            log.warning("主动聊天读状态失败：%s", exc)
            state = dict(state_manager.DEFAULTS)

        hour = int(body.get("hour") or time.localtime().tm_hour)
        hungry = float(state.get("hunger") or 0) >= 80
        late = hour >= 23 or hour < 6
        if not (hungry or late or force):
            return {"ok": False, "reason": "no_reason", "hour": hour,
                    "hunger": round(float(state.get("hunger") or 0), 1)}

        reason = "hungry" if hungry else ("late" if late else "heartbeat")
        nudge = {
            "hungry": "（你现在有点饿了，想催主人喂饭，主动说一句。）",
            "late": "（已经这个点了，你想催主人去睡觉，主动说一句。）",
            "heartbeat": "（没有新消息，你想主动跟主人说句话，撒个娇或者关心一下。）",
        }[reason]

        try:
            result = await run_in_threadpool(
                llm_client.reply_to_message, nudge, state, None, None, None, True,
            )
        except Exception as exc:                        # noqa: BLE001
            log.warning("主动聊天模型失败：%s", exc)
            return {"ok": False, "reason": reason, "error": "llm_failed"}

        text = str(result.get("reply") or result.get("text") or "").strip()
        if not text:
            return {"ok": False, "reason": reason, "error": "empty"}

        if config.vts_enabled:
            try:
                await run_in_threadpool(
                    avatar.drive, result.get("emotion"),
                    result.get("vts_action") or result.get("action"),
                )
            except Exception as exc:                    # noqa: BLE001
                log.warning("主动聊天驱动 VTS 失败：%s", exc)

        log.info("主动聊天：reason=%s emotion=%s action=%s",
                 reason, result.get("emotion"), result.get("action"))
        return {
            "ok": True,
            "reason": reason,
            "text": text,
            "reply": text,
            "emotion": result.get("emotion"),
            "action": result.get("action"),
            "mood": state_manager.snapshot_prompt_line(state) if hasattr(state_manager, "snapshot_prompt_line") else "",
        }


    return app


app = create_app()


def _cli_overrides(argv):
    """支持 --host / --port / --host=1.2.3.4 三种写法（Electron 会传这两个参数）。"""
    host, port = cfg.host, cfg.port
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--host" and i + 1 < len(argv):
            host = argv[i + 1]
            i += 2
            continue
        if a == "--port" and i + 1 < len(argv):
            try:
                port = int(argv[i + 1])
            except ValueError:
                pass
            i += 2
            continue
        if a.startswith("--host="):
            host = a.split("=", 1)[1]
        elif a.startswith("--port="):
            try:
                port = int(a.split("=", 1)[1])
            except ValueError:
                pass
        i += 1
    return host, port


if __name__ == "__main__":
    import uvicorn

    install_log_sanitizer()
    _host, _port = _cli_overrides(sys.argv[1:])
    uvicorn.run(app, host=_host, port=_port, log_level="info")
