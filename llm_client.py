#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
llm_client.py —— 第二步：大模型调用封装

职责：
  读状态 → 拼 Prompt → 请求模型 → 解析 JSON → 仲裁情绪 → 返回结构化结果。

三条工程原则：
  1. 绝不抛异常给上层。QQ 桥接层拿到的一定是 dict，最差也是一个兜底回复，
     否则一条解析失败就会让机器人"已读不回"。
  2. 没有 API Key 也能跑。切到 mock 模式用关键词规则回复，
     方便先把整条链路（含第三步 VTS）跑通，再填 Key。
  3. 不硬编码任何密钥。全部走环境变量，代码可以安全提交。

环境变量：
  LLM_API_KEY     必填（为空则进 mock 模式）
  LLM_BASE_URL    默认 https://api.deepseek.com/v1（任何 OpenAI 兼容端点都行）
  LLM_MODEL       默认 deepseek-chat
  LLM_TIMEOUT     默认 30 秒
  LLM_JSON_MODE   设 1 则带 response_format={"type":"json_object"}
  LLM_MAX_TOKENS  输出预算上限，默认 512（不是实际花费）
  LLM_THINKING    disabled = 关掉"先思考再回答"（智谱 GLM-4.5/4.6/4.7 必须关，
                  否则思考过程吃光预算、正文返回空字符串）；默认 auto 不干预
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import env_loader
from prompt_engine import build_prompt, map_emotion, parse_reply, resolve_emotion
from state_manager import get_state

log = logging.getLogger("pet.llm")

# 项目根目录：.env 永远按"脚本所在目录"找，不依赖启动时的工作目录
BASE_DIR = Path(__file__).resolve().parent


def load_env() -> None:
    """读项目目录下的 .env（再兜底读一次当前目录的 .env）。

    真正的读取逻辑在 env_loader：环境变量为空时也会被 .env 覆盖，
    避免"系统里有个空 LLM_API_KEY，导致填了 Key 也读不到"；
    reload 模式下从 .env 来的值跟着文件走，改 .env 不用重启。
    """
    env_loader.load_env(reload=True)


def refresh_config() -> None:
    """重新从环境变量读取配置。

    模块级常量在 import 时就固定了，如果入口是"先 import 后 load_dotenv"的顺序，
    就会永远读到空 Key、永远进 mock。启动时调一次这个函数即可避免。
    """
    global API_KEY, BASE_URL, MODEL, TIMEOUT, JSON_MODE, MAX_TOKENS, THINKING, FALLBACK_MODEL, TEMPERATURE
    load_env()
    API_KEY = os.environ.get("LLM_API_KEY", "").strip()
    # .env 里写了 LLM_MODEL= （空值）时也要回落到默认值，否则请求会带空 model
    BASE_URL = (os.environ.get("LLM_BASE_URL", "").strip() or "https://api.deepseek.com/v1").rstrip("/")
    MODEL = os.environ.get("LLM_MODEL", "").strip() or "deepseek-chat"
    try:
        TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "30"))
    except ValueError:
        TIMEOUT = 30.0
    JSON_MODE = os.environ.get("LLM_JSON_MODE", "0") == "1"
    try:
        # 这是"最多给多少"，不是"一定花多少"：够用就行，留余量给会思考的模型
        MAX_TOKENS = int(os.environ.get("LLM_MAX_TOKENS", "512"))
    except ValueError:
        MAX_TOKENS = 512
    # 智谱 GLM-4.5/4.6/4.7 这类"先思考再回答"的模型：thinking=disabled 能直接出正文，
    # 否则思考过程会把 max_tokens 全吃掉，content 返回空字符串。
    THINKING = os.environ.get("LLM_THINKING", "auto").strip().lower()
    # 主模型拥堵时的替补（留空 = 不换）
    FALLBACK_MODEL = os.environ.get("LLM_MODEL_FALLBACK", "").strip()
    # 语气起伏：0.75 是"有情绪但不乱编"的甜点区（老版硬编码 0.85，偶尔会飘）
    try:
        TEMPERATURE = float(os.environ.get("LLM_TEMPERATURE", "0.75"))
    except ValueError:
        TEMPERATURE = 0.75
    TEMPERATURE = min(1.0, max(0.0, TEMPERATURE))


def env_file_state() -> dict[str, Any]:
    """给日志/自检用：.env 到底找到没有、Key 填没填（不泄露 Key 内容）。"""
    env_path = BASE_DIR / ".env"
    return {
        "env_file": str(env_path),
        "env_file_exists": env_path.exists(),
        "key_present": bool(API_KEY),
        "key_hint": ("已配置（%d 位）" % len(API_KEY)) if API_KEY else "未配置",
    }


def is_real_mode() -> bool:
    return bool(API_KEY)


def describe() -> str:
    """一句人话，直接打日志用：当前到底调真实模型还是走 mock。"""
    if API_KEY:
        return "真实模型调用：%s @ %s" % (MODEL, BASE_URL)
    state = env_file_state()
    reason = "没找到 %s" % state["env_file"] if not state["env_file_exists"] else "LLM_API_KEY 为空或没生效"
    return "Mock 兜底模式（%s）——回复是固定台词，不是模型生成的" % reason


def diagnose() -> dict[str, Any]:
    """配置体检：给启动日志和 /api/status 用，一个字段说清一件事，绝不带 Key 内容。

    每次调用都重新读一遍 .env：填了 Key 不重启服务，15 秒内前端就能看到"已切到真实模型"。
    """
    refresh_config()
    env_path = BASE_DIR / ".env"
    info: dict[str, Any] = {
        "cwd": str(Path.cwd()),
        "env_file": str(env_path),
        "env_file_exists": env_path.exists(),
        "llm_mode": "real" if API_KEY else "mock",
        "llm_model": MODEL,
        "llm_fallback": FALLBACK_MODEL or None,
        "llm_base_url": BASE_URL,
        "llm_thinking": THINKING,
        "llm_max_tokens": MAX_TOKENS,
        "llm_temperature": TEMPERATURE,
        "llm_key_len": len(API_KEY),
        "llm_key_source": env_loader.source_of("LLM_API_KEY") if API_KEY else None,
    }
    if API_KEY:
        info["llm_hint"] = "已读到 Key（%d 位，来自 %s）" % (len(API_KEY), info["llm_key_source"])
    elif not env_path.exists():
        info["llm_hint"] = "没找到配置文件 %s" % env_path
    else:
        info["llm_hint"] = "配置文件在（%s），但 LLM_API_KEY 是空的" % env_path
    return info


def log_startup_mode() -> None:
    """启动时打一行明确的体检结果——"Key 到底读到没有"必须一眼可见。"""
    info = diagnose()
    if info["llm_mode"] == "real":
        log.info("API Key 已加载，长度 %d（来源：%s）→ 真实模型 %s @ %s",
                 info["llm_key_len"], info["llm_key_source"], info["llm_model"], info["llm_base_url"])
    else:
        log.warning("警告：未找到 API Key —— %s；当前为 Mock 兜底模式，回复是固定台词。", info["llm_hint"])


# 初始值：import 时先读一次，随后由入口调用 refresh_config() 校正
API_KEY = os.environ.get("LLM_API_KEY", "").strip()
BASE_URL = (os.environ.get("LLM_BASE_URL", "").strip() or "https://api.deepseek.com/v1").rstrip("/")
MODEL = os.environ.get("LLM_MODEL", "").strip() or "deepseek-chat"
TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "30"))
JSON_MODE = os.environ.get("LLM_JSON_MODE", "0") == "1"
MAX_TOKENS = int(os.environ.get("LLM_MAX_TOKENS", "512") or 512)
THINKING = os.environ.get("LLM_THINKING", "auto").strip().lower()
FALLBACK_MODEL = os.environ.get("LLM_MODEL_FALLBACK", "").strip()
try:
    TEMPERATURE = float(os.environ.get("LLM_TEMPERATURE", "0.75"))
except ValueError:
    TEMPERATURE = 0.75
TEMPERATURE = min(1.0, max(0.0, TEMPERATURE))

# 网络挂了 / 解析彻底失败时的兜底。宁可回一句含糊的话，也不能沉默。
FALLBACK_REPLY = "……信号有点差，等我一下下。"

# mock 模式只提醒一次
_mock_warned = False


# --------------------------------------------------------------------------- #
# 底层 HTTP
# --------------------------------------------------------------------------- #

def chat_completion(
    messages: list[dict[str, str]],
    temperature: float | None = None,
    max_tokens: int | None = None,
    timeout: float | None = None,
) -> str:
    """
    调一次 OpenAI 兼容的 /chat/completions，返回纯文本。
    失败直接抛异常，由上层统一兜底（这里不吞异常，方便排查）。

    temperature 默认取 TEMPERATURE（LLM_TEMPERATURE，0.75 —— 有点起伏但不至于胡说），
    桌宠要的是"有情绪"，0.9 以上会开始乱编，0.5 以下又会变成客服腔。

    max_tokens 不传就用 LLM_MAX_TOKENS（默认 512）。注意这是预算上限，
    不是实际花费——思考型模型在能思考的时候会把预算全用在思考上，
    正文就是空的，所以配套用 LLM_THINKING=disabled 关掉思考。
    """
    payload: dict[str, Any] = {
        "model": MODEL,
        "messages": messages,
        "temperature": TEMPERATURE if temperature is None else temperature,
        "max_tokens": max_tokens if max_tokens is not None else MAX_TOKENS,
    }
    if JSON_MODE:
        payload["response_format"] = {"type": "json_object"}
    if THINKING == "disabled":
        # 智谱 / 部分国产推理模型认这个字段；其它厂商会忽略未知字段
        payload["thinking"] = {"type": "disabled"}

    request = urllib.request.Request(
        f"{BASE_URL}/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {API_KEY}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout or TIMEOUT) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # 把服务端的错误体带出来：429/400 的原因（额度、模型名、参数）都写在这里
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:400]
        except Exception:                       # noqa: BLE001
            pass
        raise RuntimeError(f"模型接口 HTTP {exc.code}：{detail or exc.reason}") from exc
    return body["choices"][0]["message"]["content"]


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #

# 这些字样代表"过一会儿再试可能就好了"，值得重试；其余（401/404/余额不足）重试也是白搭
_TRANSIENT_HINTS = ("HTTP 429", "HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504",
                    "timed out", "timeout", "URLError", "Connection")


def _call_with_retry(messages: list[dict[str, str]], attempts: int = 3) -> str:
    """调模型；碰上限流/超时/网关抖动就退避重试，其余错误立刻抛出。"""
    last_error: Exception | None = None
    for index in range(attempts):
        try:
            return chat_completion(messages)
        except Exception as exc:                # noqa: BLE001
            last_error = exc
            text = str(exc)
            transient = any(hint in text for hint in _TRANSIENT_HINTS)
            if not transient or index == attempts - 1:
                raise
            delay = 1.2 * (index + 1)
            log.warning("模型接口临时失败（%s），%.1f 秒后重试", text[:120], delay)
            time.sleep(delay)
    raise last_error if last_error else RuntimeError("模型接口调用失败")


def _call_model_chain(messages: list[dict[str, str]]) -> str:
    """先用 LLM_MODEL；它彻底失败（通常是免费模型拥堵）就换 LLM_MODEL_FALLBACK。

    桌宠回话等不起：主模型 429 三次之后还死磕，用户看到的就是"信号不好"，
    所以这里换一个更稳的模型救场，而不是把错误抛给上层。
    """
    global MODEL
    try:
        return _call_with_retry(messages)
    except Exception as exc:                    # noqa: BLE001
        fallback = FALLBACK_MODEL.strip()
        if not fallback or fallback == MODEL:
            raise
        log.warning("主模型 %s 失败（%s），改用兜底模型 %s", MODEL, str(exc)[:120], fallback)
        primary = MODEL
        try:
            MODEL = fallback
            return _call_with_retry(messages, attempts=2)
        finally:
            MODEL = primary


def reply_to_message(
    user_text: str,
    state: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
    db_path: str | None = None,
    persona: str | None = None,
    include_memory: bool = False,
) -> dict[str, Any]:
    """
    一次完整的"收到消息 → 想好怎么回"。

    参数
      user_text      用户这条消息
      state          当前状态；不传就自己 get_state()（会顺带做时间衰减）
      history        近期对话 [{"role": "user"/"assistant", "content": "..."}]
      db_path        state_manager 的数据库路径（测试用）
      persona        覆盖默认人设
      include_memory 是否注入 MEMORY_FRAGMENTS.txt（含隐私，只有私聊才该传 True）

    返回
      {
        "reply":   "回复文本",
        "emotion": "angry",            # 已仲裁过，必定在白名单内
        "action":  "shake_head",
        "ok":      True,               # 模型输出是否是合法 JSON
        "mock":    False,              # 是否走了离线路由
        "error":   None,               # 出错时的原因（已兜底）
        "state":   {...},              # 本轮使用的状态快照
      }
    """
    state = state or get_state(db_path=db_path)
    system_prompt = build_prompt(state, persona=persona, include_memory=include_memory)
    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
    for turn in (history or [])[-6:]:          # 只带最近 3 轮，控制成本
        if turn.get("role") in ("user", "assistant") and turn.get("content"):
            messages.append({"role": turn["role"], "content": str(turn["content"])[:500]})
    messages.append({"role": "user", "content": user_text[:1000]})

    if not API_KEY:
        global _mock_warned
        if not _mock_warned:                       # 只提醒一次，别刷屏
            _mock_warned = True
            log.warning("回复走 Mock 兜底：%s", describe())
        result = _mock_reply(user_text, state)
        result["state"] = state
        return result

    for attempt in (1, 2):
        try:
            raw = _call_model_chain(messages)
            parsed = parse_reply(raw)
            if parsed["ok"] and parsed["reply"]:
                label, source = resolve_emotion(parsed["emotion"], state)
                return {
                    "reply": parsed["reply"],
                    "emotion": label,
                    "action": parsed["action"] or "none",
                    "ok": True,
                    "mock": False,
                    "error": None,
                    "emotion_source": source,
                    "state": state,
                }
            # 模型没按格式来：怼它一句，再试一次
            if attempt == 1:
                messages.append({"role": "assistant", "content": raw[:400]})
                messages.append({
                    "role": "user",
                    "content": "格式不对。只输出那个 JSON 对象，不要任何其他文字。",
                })
                continue
            # 第二次仍不合格：用它的文字 + 规则情绪
            label, source = map_emotion(state)
            return {
                "reply": parsed["reply"] or _clean_text(raw),
                "emotion": label,
                "action": "none",
                "ok": False,
                "mock": False,
                "error": "模型输出无法解析为 JSON",
                "emotion_source": source,
                "state": state,
            }
        except Exception as exc:                       # noqa: BLE001 网络/解析一律兜底
            if attempt == 2:
                label, source = map_emotion(state)
                return {
                    "reply": FALLBACK_REPLY,
                    "emotion": label,
                    "action": "tilt_head",
                    "ok": False,
                    "mock": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "emotion_source": source,
                    "state": state,
                }
            time.sleep(0.6)                            # 轻微退避再试

    raise RuntimeError("unreachable")


def _clean_text(raw: str) -> str:
    """把模型输出的杂讯清掉，只留一句人话。"""
    text = re.sub(r"```.*?```", "", raw, flags=re.S)
    text = text.strip().strip('"').strip()
    return text[:120] or FALLBACK_REPLY


# --------------------------------------------------------------------------- #
# 离线模式：没有 Key 时也能把链路跑通
# --------------------------------------------------------------------------- #

_MOCK_RULES: list[tuple[tuple[str, ...], str, str, str]] = [
    (("饿", "吃饭", "吃的", "喂"), "饿了……有吃的吗？", "hungry", "eat"),
    (("晚安", "睡", "困"), "困了，我先眯一会儿。", "sleepy", "yawn"),
    (("可爱", "好看", "喜欢", "厉害", "棒"), "哼，才、才不是为了你才这样的。", "shy", "look_away"),
    (("笨", "滚", "讨厌", "烦", "闭嘴"), "……你再说一遍？", "angry", "shake_head"),
    (("早",), "早上好，今天也一起吧。", "happy", "wave"),
    (("你好", "在吗", "hi", "hello"), "在的，叫我干嘛。", "neutral", "nod"),
]


def _mock_reply(user_text: str, state: dict[str, Any]) -> dict[str, Any]:
    """关键词兜底回复：没有 Key 时的替身，不是给生产用的。"""
    text = user_text or ""
    for keywords, reply, emotion, action in _MOCK_RULES:
        if any(word in text.lower() for word in keywords):
            label, source = resolve_emotion(emotion, state)   # 和真实链路走同一套仲裁
            return {
                "reply": reply,
                "emotion": label,
                "action": action,
                "ok": True,
                "mock": True,
                "error": None,
                "emotion_source": source,
            }
    label, source = map_emotion(state)
    return {
        "reply": "唔……我在听。",
        "emotion": label,
        "action": "tilt_head",
        "ok": True,
        "mock": True,
        "error": None,
        "emotion_source": source,
    }


# --------------------------------------------------------------------------- #
# 自测
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    import tempfile

    tmp_db = os.path.join(tempfile.gettempdir(), "pet_llm_demo.db")
    if os.path.exists(tmp_db):
        os.remove(tmp_db)

    # 造一个"饿 + 有点不爽"的状态，方便看 Prompt 和情绪仲裁
    from state_manager import set_state
    demo = set_state(tmp_db, valence=-55, arousal=65, dominance=30, hunger=88, affection=42)

    print("=" * 78)
    print("运行模式：", "真实 API（" + MODEL + "）" if API_KEY else "离线 mock（未设置 LLM_API_KEY）")
    print("=" * 78)
    print()

    for message in ("我回来了，今天好累", "你是不是又饿着了", "鲸娘真可爱"):
        out = reply_to_message(message, state=demo, db_path=tmp_db)
        print(f"用户：{message}")
        print(f"鲸娘：{out['reply']}")
        print(f"      emotion={out['emotion']} action={out['action']} "
              f"ok={out['ok']} mock={out['mock']}")
        if out.get("emotion_source"):
            print(f"      情绪来源：{out['emotion_source']}")
        if out.get("error"):
            print(f"      错误（已兜底）：{out['error']}")
        print()

    print("=" * 78)
    print("容错测试：直接喂脏数据给 parse_reply")
    print("=" * 78)
    dirty = '模型说：```json\n{"reply":"哼！","emotion":"生气","action":"摇头"}\n```'
    print(parse_reply(dirty))

    os.remove(tmp_db)
