#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""api_bridge.py —— 前端页面用的 HTTP 适配层，只做"翻译"，不改业务。

边界（写死在注释里，方便以后 review）：
  1. 不改 state_manager.py / llm_client.py / prompt_engine.py / vts_controller.py 一行代码，
     只调用它们已有的公开函数：
       state_manager.get_state()         读状态（内部自带时间衰减）
       state_manager.update_state(...)   施加一次互动（chat / feed）
       llm_client.reply_to_message(...)  拼 Prompt → 调模型 → 返回 {reply, emotion, action}
  2. 不复制 main.py 里的 Guard（白名单 / 限流 / 幂等）
     —— 那套是 QQ 通道的准入控制，本机页面只有一个用户，重复加只会误伤自己。
  3. VTS 复用 main.py 在 lifespan 里建好的 AvatarDriver（request.app.state.avatar），
     不另开第二条 WebSocket 连接；VTS 没启动 / 热键没建时自动跳过，不影响页面聊天。

接口：
  POST /api/chat   {"text": "..."}   -> {"reply": "...", "emotion": "...", ...}
  POST /api/feed   body 可为空       -> {"status": "ok", "reply": "啊呜！谢谢主人！"}
"""
from __future__ import annotations

import sys

import logging
import os
import threading
from pathlib import Path
from typing import Any

# 与 main.py 同一约定：必须在 import llm_client 之前读 .env，
# 因为 llm_client 在 import 时就先定了一份配置（随后还会 refresh_config 校正）。
# 读取逻辑统一在 env_loader，不依赖启动时的工作目录。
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

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request  # noqa: E402
from fastapi.concurrency import run_in_threadpool      # noqa: E402
from pydantic import BaseModel, Field                  # noqa: E402

import llm_client      # noqa: E402
import state_manager   # noqa: E402

# import 之后再校正一次：不管入口是怎么配置日志/环境的，这里都以磁盘上的 .env 为准
llm_client.refresh_config()

log = logging.getLogger("pet.api")

# 启动时把"真实模型 / Mock 兜底"打出来：复读问题一眼就能定位
log.info("大模型运行模式：%s", llm_client.describe())
llm_client.log_startup_mode()

router = APIRouter(prefix="/api", tags=["web-pet"])

MAX_TEXT_CHARS = 1000
FEED_REPLY = "啊呜！谢谢主人！"

# 页面会话的短记忆（只在内存，重启就忘，和 main.py 的 HistoryStore 定位一致）。
# 不放进 main.py 的 HistoryStore 是因为那是 create_app 的闭包变量，外部拿不到；
# 这里自己存一份，最多 3 轮，够模型接着话题聊。
_MAX_HISTORY_ITEMS = 6
_history: list[dict[str, str]] = []
_history_lock = threading.Lock()


class ChatIn(BaseModel):
    """前端约定的请求体：{"text": "用户输入"}。"""

    text: str = Field(..., max_length=MAX_TEXT_CHARS)


def _remember(user_text: str, assistant_text: str) -> None:
    with _history_lock:
        _history.append({"role": "user", "content": user_text[:300]})
        _history.append({"role": "assistant", "content": assistant_text[:300]})
        del _history[:-_MAX_HISTORY_ITEMS]


def _mood(state: dict[str, Any] | None) -> dict[str, Any]:
    """把状态摘成前端能用的小字典（不含 last_update_time 这类内部字段）。"""
    if not state:
        return {}
    return {
        "valence": round(float(state.get("valence", 0.0)), 1),
        "arousal": round(float(state.get("arousal", 0.0)), 1),
        "dominance": round(float(state.get("dominance", 0.0)), 1),
        "hunger": round(float(state.get("hunger", 0.0)), 1),
        "affection": round(float(state.get("affection", 0.0)), 1),
        "label": state.get("_label") or "",
    }


def _vts_enabled_by_env() -> bool:
    """沿用 main.py 的 PET_VTS_ENABLED 语义（默认开），免得页面绕过用户的关闭开关。"""
    return os.environ.get("PET_VTS_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on")


def _avatar_driver(request: Request) -> Any:
    """取 main.py 在 lifespan 里建好的 AvatarDriver；没有就走 null 分支。"""
    if not _vts_enabled_by_env():
        return None
    return getattr(request.app.state, "avatar", None)   # lifespan 里赋值，独立使用时可能不存在


def _drive_sync(driver: Any, emotion: str | None, action: str | None) -> Any:
    """同步驱动 VTS（BackgroundTasks 会把它丢进线程池，绝不阻塞回复）。"""
    try:
        return driver.drive(emotion, action)
    except Exception as exc:                              # noqa: BLE001  VTS 挂了不能影响回复
        log.warning("VTS 触发失败（已忽略）：%s", exc)
        return None


@router.get("/status")
async def status(request: Request) -> dict[str, Any]:
    """前端自检用：现在是真实模型还是 Mock、.env 找到没有、VTS 状态如何。

    只暴露"有没有配 Key、多长、从哪读的"，绝不返回 Key 本身。
    """
    info = llm_client.diagnose()      # 每次请求都重读环境，服务改配置不用重启也能看出来
    driver = _avatar_driver(request)
    vts = {}
    if driver is not None:
        try:
            vts = driver.status() or {}
        except Exception as exc:                      # noqa: BLE001
            vts = {"error": str(exc)}

    return {
        "llm_mode": info["llm_mode"],
        "llm_provider": info.get("llm_provider"),
        "llm_local": info.get("llm_local", False),
        "llm_model": info["llm_model"] if info["llm_mode"] == "real" else None,
        "llm_fallback": info["llm_fallback"] if info["llm_mode"] == "real" else None,
        "llm_base_url": info["llm_base_url"] if info["llm_mode"] == "real" else None,
        "llm_key": ("已配置（%d 位）" % info["llm_key_len"]) if info["llm_key_len"] else "未配置",
        "llm_key_len": info["llm_key_len"],
        "llm_key_source": info["llm_key_source"],
        # 首启引导用：本地模型不需要 Key；云端必须真有 Key 才算"配好了"。
        "llm_configured": bool(info.get("llm_local")) or bool(info["llm_key_len"]),
        "llm_hint": info["llm_hint"],
        "env_file": info["env_file"],
        "env_file_exists": info["env_file_exists"],
        "cwd": info["cwd"],
        "persona": _persona_info(),
        "vts": vts,
    }


def _persona_info() -> dict[str, Any]:
    """当前人格从哪来（前端那行小字用它）：有 PERSONA_LOAD.txt 就是自定义，没有就是内置。"""
    try:
        import prompt_engine

        return prompt_engine.persona_source()
    except Exception as exc:                          # noqa: BLE001
        return {"file": "PERSONA_LOAD.txt", "custom": False, "source": "未知", "error": str(exc)}


@router.get("/state")
async def state() -> dict[str, Any]:
    """只读：给网页的状态面板定时刷新用。

    只调 state_manager.get_state()（它内部的离线衰减逻辑照旧），
    不施加任何互动、不改任何业务字段，做完就返回。
    """
    try:
        st = await run_in_threadpool(state_manager.get_state)
    except Exception as exc:                              # noqa: BLE001
        log.exception("读状态失败：%s", exc)
        st = dict(state_manager.DEFAULTS)
    return {"ok": True, "mood": _mood(st)}


@router.post("/chat")
async def chat(payload: ChatIn, request: Request, background: BackgroundTasks) -> dict[str, Any]:
    """收一条文本 → 状态 + 模型 → 回复，并把情绪/动作交给 VTS。"""
    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="text 不能为空")

    # 读状态（get_state 内部会按离线时长做衰减并落库）
    try:
        state = await run_in_threadpool(state_manager.get_state)
    except Exception as exc:                              # noqa: BLE001
        log.exception("读状态失败，用默认值继续：%s", exc)
        state = dict(state_manager.DEFAULTS)

    with _history_lock:
        history = list(_history)

    # llm_client 是同步 urllib 实现，必须丢线程池，否则会卡住整个事件循环
    # 本地网页只有主人自己看，等价于私聊 → 允许注入记忆碎片（群聊通道不会走这里）
    try:
        result = await run_in_threadpool(
            llm_client.reply_to_message, text, state, history, None, None, True,
        )
    except Exception as exc:                              # noqa: BLE001  模型层号称不抛，再兜一层
        log.exception("模型调用异常，改用兜底文字：%s", exc)
        fallback_text = (llm_client.LOCAL_FALLBACK_REPLY
                         if llm_client.is_local_provider() else llm_client.FALLBACK_REPLY)
        result = {"reply": fallback_text, "emotion": "sad",
                  "action": "tilt_head", "ok": False, "mock": False}

    default_reply = (llm_client.LOCAL_FALLBACK_REPLY
                     if llm_client.is_local_provider() else llm_client.FALLBACK_REPLY)
    reply = str(result.get("reply") or default_reply).strip()
    emotion = result.get("emotion")
    action = result.get("action")

    # 更新情绪状态：页面聊天按 "chat" 记（与 main.py 里 detect_interaction 的默认分支一致）
    try:
        new_state = await run_in_threadpool(state_manager.update_state, "chat")
    except Exception as exc:                              # noqa: BLE001
        log.warning("更新状态失败：%s", exc)
        new_state = state

    # 动作放在响应之后执行：VTS 没开会重连一次（约 1 秒），不该让聊天等它
    driver = _avatar_driver(request)
    if driver is not None:
        # VTS 热键仍用旧动作名（nod/shake_head…），模型动作组名走 motion 字段
        background.add_task(_drive_sync, driver, emotion, result.get("vts_action") or action)

    _remember(text, reply)

    # 只打模式与情绪，不打用户原话（聊天内容不进日志）
    log.info("WEB 聊天：mode=%s emotion=%s action=%s",
             "mock" if result.get("mock") else "real", emotion, action)

    return {
        "reply": reply,                                   # 前端约定的字段
        "text": reply,                                    # 2.0 契约：text 与 reply 同义
        "emotion": emotion,
        "action": action,                                 # 模型真实动作组名（Idle/Tap_Nod/…）
        "mood": _mood(new_state),
        "ok": bool(result.get("ok", True)),
        "mock": bool(result.get("mock", False)),
        "llm_mode": "mock" if result.get("mock") else "real",
    }


@router.post("/feed")
async def feed(request: Request, background: BackgroundTasks) -> dict[str, Any]:
    """喂饭：更新状态 + 触发 VTS 的吃饭热键。body 可以不传。"""
    try:
        state = await run_in_threadpool(state_manager.update_state, "feed")
    except Exception as exc:                              # noqa: BLE001
        log.exception("喂饭更新状态失败：%s", exc)
        raise HTTPException(status_code=500, detail=f"状态更新失败：{exc}") from exc

    # action="eat" → prompt_engine.ACTION_HOTKEYS["eat"] = "Action_Eat"
    driver = _avatar_driver(request)
    if driver is not None:
        background.add_task(_drive_sync, driver, None, "eat")

    return {
        "status": "ok",
        "reply": FEED_REPLY,
        "emotion": "happy",
        "action": "eat",
        "mood": _mood(state),
    }

