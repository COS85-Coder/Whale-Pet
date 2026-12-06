# -*- coding: utf-8 -*-
"""
设置面板的后端：读写 .env 里的模型配置、扫描模型目录、编辑人设文件。

设计原则（和项目其它部分一致）：
1. **密钥不过网**：GET 只返回"有没有配、多长、掩码后长什么样"，绝不返回明文 Key；
2. **写文件可回滚**：改人设前先备份成 PERSONA_LOAD.txt.bak.<时间戳>；
3. **改动即生效**：写完调 env_loader 重载 + llm_client.refresh_config()，
   不需要重启进程（"重启后端"只是给极端情况的兜底按钮）；
4. **前后端都校验**：UI 的红字是给用户看的，后端的 400 是给脚本看的，
   任何一方被绕过都不会写出坏配置。
"""
from __future__ import annotations


import asyncio
import json
import os
import re
import shlex
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

_APP_DIR = Path(
    (os.environ.get("PET_ROOT") or "").strip()
    or os.path.dirname(os.path.abspath(
        sys.executable if getattr(sys, "frozen", False) else __file__
    ))
)
# 冻结成 exe（PyInstaller）后，__file__ 指向临时解包目录，配置和网页都在 exe 旁边，
# 所以统一按"exe 所在目录"找文件；直接跑 .py 时就是本文件所在目录。
BASE_DIR = _APP_DIR
ENV_PATH = Path(os.environ.get("PET_ENV_FILE") or (BASE_DIR / ".env"))
PERSONA_FILE = BASE_DIR / "PERSONA_LOAD.txt"
MODELS_DIR = BASE_DIR / "static" / "models"

router = APIRouter(prefix="/api/settings", tags=["settings"])

PROVIDERS = {
    "zhipu": {"label": "智谱 BigModel（云端）", "needs_key": True,
              "base_url": "https://open.bigmodel.cn/api/paas/v4", "model": "glm-4-flash"},
    "deepseek": {"label": "DeepSeek（云端）", "needs_key": True,
                 "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"},
    "ollama": {"label": "本地 Ollama（离线）", "needs_key": False,
               "base_url": "http://127.0.0.1:11434/v1", "model": "qwen2.5:7b"},
}

# 本地模型的"档位"：给不想记模型名的用户一个下拉。
# 数字来自官方文档的推荐显存，只作选型参考，不做硬性检查（Ollama 自己会量化/换层）。
OLLAMA_TIERS = [
    {"id": "standard", "label": "标准版 · qwen2.5:7b", "model": "qwen2.5:7b",
     "note": "约 6GB 显存，普通显卡/核显都能跑，速度最快"},
    {"id": "advanced", "label": "进阶版 · qwen2.5:14b", "model": "qwen2.5:14b",
     "note": "约 12GB 显存，逻辑更强，中高端显卡"},
    {"id": "full", "label": "满血版 · qwen2.5:32b", "model": "qwen2.5:32b",
     "note": "约 24GB 显存，答质最好，需要 4090/50 系这个级别"},
    {"id": "llama70", "label": "满血版 · llama3.1:70b", "model": "llama3.1:70b",
     "note": "约 48GB 显存（或大内存 + CPU 推理），很慢但最聪明"},
    {"id": "custom", "label": "自定义…", "model": "", "note": "自己填模型名，例如 qwen2.5-coder:7b"},
]

OLLAMA_SITE = "https://ollama.com/download"
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$")
_KEY_RE = re.compile(r"^[A-Za-z0-9._\-]{16,160}$")
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1", "0.0.0.0")


# --------------------------------------------------------------------------- #
# .env 读写
# --------------------------------------------------------------------------- #

def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _set_env(text: str, key: str, value: str) -> str:
    """改一行 `KEY=...`，保留文件里其它注释和顺序；没有就追加到末尾。

    被注释掉的旧行（`# KEY=old`）也会被替换成本行，避免"改了没生效"。
    """
    lines = text.splitlines()
    active = re.compile(r"^\s*%s\s*=" % re.escape(key))
    commented = re.compile(r"^\s*#\s*%s\s*=" % re.escape(key))
    new_line = "%s=%s" % (key, value)

    for i, line in enumerate(lines):
        if active.match(line):
            lines[i] = new_line
            return "\n".join(lines) + "\n"
    for i, line in enumerate(lines):
        if commented.match(line):
            lines[i] = new_line
            return "\n".join(lines) + "\n"

    if lines and lines[-1].strip():
        lines.append("")
    lines.append(new_line)
    return "\n".join(lines) + "\n"


def _write_env(updates: dict[str, str]) -> None:
    text = _read_text(ENV_PATH)
    for key, value in updates.items():
        text = _set_env(text, key, value)
    tmp = ENV_PATH.with_suffix(".env.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, ENV_PATH)


def _env_value(key: str) -> str:
    for line in _read_text(ENV_PATH).splitlines():
        m = re.match(r"^\s*%s\s*=(.*)$" % re.escape(key), line)
        if m:
            return m.group(1).strip().strip('"').strip("'")
    return ""


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #

def _check_url(url: str, provider: str) -> str | None:
    if not url:
        return "Base URL 不能为空"
    if len(url) > 200:
        return "Base URL 太长了"
    try:
        parsed = urlparse(url)
    except ValueError:
        return "Base URL 格式不对"
    if parsed.scheme not in ("http", "https"):
        return "Base URL 必须以 http:// 或 https:// 开头"
    if not parsed.netloc:
        return "Base URL 缺少主机名（例如 127.0.0.1:11434）"
    if provider != "ollama" and parsed.scheme != "https":
        return "云端接口请用 https://（明文 http 会泄露 Key）"
    return None


def _check_key(key: str) -> str | None:
    if not key:
        return "API Key 不能为空"
    if len(key) < 16:
        return "API Key 太短了（正常是 30 位以上）"
    if not _KEY_RE.match(key):
        return "API Key 只能包含字母、数字和 . _ -"
    return None


def _check_model(model: str) -> str | None:
    if not model:
        return "模型名不能为空"
    if not _MODEL_RE.match(model):
        return "模型名只能包含字母、数字和 . _ : / -，且不超过 80 个字符"
    return None


# --------------------------------------------------------------------------- #
# 读取当前状态
# --------------------------------------------------------------------------- #

def _mask(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 10:
        return key[:2] + "***"
    return key[:4] + "***" + key[-3:]


def _current_provider() -> str:
    p = _env_value("LLM_PROVIDER").lower()
    if p in PROVIDERS:
        return p
    base = _env_value("LLM_BASE_URL")
    if any(h in base for h in _LOCAL_HOSTS):
        return "ollama"
    return "zhipu" if "bigmodel" in base else "deepseek"


def _models() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not MODELS_DIR.is_dir():
        return out
    for folder in sorted(MODELS_DIR.iterdir(), key=lambda p: p.name.lower()):
        if not folder.is_dir() or folder.name.startswith("."):
            continue
        for f in sorted(folder.glob("*.model3.json")):
            try:
                size = f.stat().st_size
            except OSError:
                size = 0
            out.append({
                "dir": folder.name,
                "file": f.name,
                "path": "/static/models/%s/%s" % (folder.name, f.name),
                "label": folder.name,
                "size": size,
            })
    return out


def _persona_state() -> dict[str, Any]:
    import prompt_engine

    text = ""
    exists = PERSONA_FILE.is_file()
    if exists:
        try:
            text = PERSONA_FILE.read_text(encoding="utf-8")
        except OSError:
            text = ""
    # 没有 PERSONA_LOAD.txt 时：正文留空、把默认人设放进 default_text，
    # 前端据此显示「当前使用内置默认人设」并允许一键把默认人设写进文件。
    # 内测包不带任何开发者人设，用户第一次打开看到的就是这一份通用设定。
    return {
        "file": PERSONA_FILE.name,
        "exists": exists,
        "path": str(PERSONA_FILE),
        "text": text,
        "active_text": text or prompt_engine.DEFAULT_PERSONA.strip(),
        "default_text": prompt_engine.DEFAULT_PERSONA.strip(),
        "limit": 20000,
        "voice": prompt_engine.voice_enabled(),
    }


def _ollama_root(base_url: str) -> str:
    """把 OpenAI 兼容地址还原成 Ollama 根地址：http://127.0.0.1:11434/v1 -> http://127.0.0.1:11434"""
    url = (base_url or "").strip().rstrip("/")
    if url.endswith("/v1"):
        url = url[: -len("/v1")]
    return url


def _http_json(url: str, timeout: float = 2.0) -> dict[str, Any]:
    """不给代理走本地（系统代理会把 127.0.0.1 也劫走），也不发任何 Key。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read(200_000)
    return json.loads(raw.decode("utf-8", "replace") or "{}")


# --------------------------------------------------------------------------- #
# 一键拉取模型（ollama pull）
#
# 为什么要独立成"后台任务 + 轮询进度"：
#   ollama pull 要下 4~40GB，HTTP 请求不能一直挂着（浏览器/反向代理都会超时）；
#   所以 POST 立刻返回，前端每 0.8 秒读一次 GET 拿百分比。
# 为什么要能取消：
#   用户点错档位（比如手滑选了 70b）必须能停，否则硬盘和带宽都要哭。
# --------------------------------------------------------------------------- #

_PULL: dict[str, Any] = {
    "model": "", "status": "idle", "pct": 0,
    "done": "", "total": "", "speed": "", "line": "",
    "error": "", "started_at": 0.0,
}
_PULL_TASK: "asyncio.Task[Any] | None" = None
_PULL_PROC: "asyncio.subprocess.Process | None" = None

_SIZE_RE = re.compile(r"([\d.]+)\s*(B|KB|MB|GB)\s*/\s*([\d.]+)\s*(B|KB|MB|GB)", re.I)
_SPEED_RE = re.compile(r"([\d.]+)\s*(B|KB|MB|GB)/s", re.I)
_PCT_RE = re.compile(r"(\d{1,3})%")


def _ollama_bin() -> list[str]:
    """PET_OLLAMA_BIN 可以写"python xxx.py"这种带参数的，方便测试替身。"""
    raw = (os.environ.get("PET_OLLAMA_BIN") or "ollama").strip()
    try:
        parts = shlex.split(raw, posix=False)
    except ValueError:
        parts = [raw]
    if not parts:
        parts = ["ollama"]
    if parts[0].lower() == "python":
        parts[0] = sys.executable or "python"
    return parts


def _parse_pull_line(line: str) -> None:
    text = (line or "").strip()
    if not text:
        return
    _PULL["line"] = text[:200]
    m = _PCT_RE.search(text)
    if m:
        # 进度只会往前走；Ollama 会同时下多层，取最大值才不回跳
        _PULL["pct"] = max(int(_PULL["pct"]), min(100, int(m.group(1))))
    size = _SIZE_RE.search(text)
    if size:
        unit = "%s/%s" % (size.group(2), size.group(4))
        _PULL["done"] = "%s %s" % (size.group(1), size.group(2))
        _PULL["total"] = "%s %s" % (size.group(3), size.group(4))
        _PULL["unit"] = unit
    sp = _SPEED_RE.search(text)
    if sp:
        _PULL["speed"] = "%s %s/s" % (sp.group(1), sp.group(2))
    if "success" in text.lower():
        _PULL["pct"] = 100


async def _run_pull(model: str) -> None:
    global _PULL_PROC
    cmd = _ollama_bin() + ["pull", model]
    try:
        _PULL_PROC = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        _PULL.update(status="error", error="找不到 ollama 命令（没装或者不在 PATH 里）")
        return
    except Exception as exc:                       # noqa: BLE001
        _PULL.update(status="error", error="启动下载失败：%s" % exc)
        return

    proc = _PULL_PROC
    assert proc.stdout is not None
    _PULL["status"] = "running"
    buf = b""
    try:
        # 关键：ollama 用 \r 把同一行刷成新进度，readline() 会一直等到最后才有输出，
        # 所以按字节块读，自己按 \r / \n 切。
        while True:
            chunk = await proc.stdout.read(256)
            if not chunk:
                break
            buf += chunk
            while True:
                pos = min([p for p in (buf.find(b"\r"), buf.find(b"\n")) if p >= 0], default=-1)
                if pos < 0:
                    break
                piece, buf = buf[:pos], buf[pos + 1:]
                _parse_pull_line(piece.decode("utf-8", "replace"))
        if buf:
            _parse_pull_line(buf.decode("utf-8", "replace"))
    except asyncio.CancelledError:
        raise
    finally:
        code = await proc.wait()
        _PULL_PROC = None

    if _PULL["status"] == "cancelled":
        return
    if code == 0:
        _PULL.update(status="done", pct=100, error="",
                     line=_PULL["line"] or "success")
    else:
        _PULL.update(status="error",
                     error=_PULL["line"] or ("ollama pull 退出码 %s" % code))


def _pull_public() -> dict[str, Any]:
    """给前端看的快照（不含进程对象）。"""
    out = {k: _PULL[k] for k in
           ("model", "status", "pct", "done", "total", "speed", "line", "error")}
    out["running"] = _PULL["status"] in ("running", "starting")
    if _PULL["started_at"]:
        out["elapsed"] = round(time.time() - _PULL["started_at"], 1)
    return out


def probe_ollama(base_url: str) -> dict[str, Any]:
    """检测本机 Ollama：是否在跑、版本、装了哪些模型。

    返回结构给前端直接用，不抛异常（任何失败都变成 ok=False + reason）。
    """
    root = _ollama_root(base_url)
    out: dict[str, Any] = {
        "ok": False, "root": root, "running": False, "version": "",
        "models": [], "reason": "", "detail": "",
        "site": OLLAMA_SITE, "tiers": OLLAMA_TIERS,
    }
    if not re.match(r"^https?://[^^\s/]+", root or ""):
        out["reason"] = "bad_url"
        out["detail"] = "Base URL 格式不对，检测不到本地服务"
        return out

    try:
        ver = _http_json(root + "/api/version", timeout=2.0)
        out["version"] = str(ver.get("version") or "")
        out["running"] = True
    except urllib.error.HTTPError as exc:            # 端口开着但不是 Ollama
        out["reason"] = "not_ollama"
        out["detail"] = "这个端口有服务，但不像 Ollama（HTTP %s）" % exc.code
        return out
    except Exception as exc:                          # 连不上 / 超时
        out["reason"] = "not_running"
        out["detail"] = "连不上 %s（%s）" % (root, type(exc).__name__)
        return out

    try:
        tags = _http_json(root + "/api/tags", timeout=3.0)
        models = []
        for item in tags.get("models") or []:
            name = str(item.get("name") or item.get("model") or "")
            if not name:
                continue
            models.append({
                "name": name,
                "size": int(item.get("size") or 0),
                "family": (item.get("details") or {}).get("family") or "",
            })
        out["models"] = models
    except Exception as exc:
        out["detail"] = "能连上但读不到模型列表（%s）" % type(exc).__name__

    out["ok"] = True
    return out


# --------------------------------------------------------------------------- #
# 界面开关：和模型配置一样写进 .env，统一由 /api/settings 读、/api/settings/ui 写。
# 前端不放 localStorage —— 换电脑/清缓存/重装都不会丢，也能在接口里直接查到。
# --------------------------------------------------------------------------- #

# 前端字段名 -> .env 键名
UI_BOOL_KEYS: dict[str, str] = {
    "show_stat_panel": "SHOW_STAT_PANEL",   # 显示状态条（饥饿 / 好感 / 心情）
    "touch_interactive": "TOUCH_INTERACTIVE",  # 触摸互动（摸头/耳朵/脸/手/肚子/脚）
}
# 只有触摸互动默认开；其它开关沿用"没写就是关"
UI_BOOL_DEFAULTS: dict[str, bool] = {
    "touch_interactive": True,
}
_TRUE_WORDS = ("1", "true", "yes", "on")

# 界面枚举项：皮肤（托盘菜单「皮肤」用，sprite = Q版像素皮，live2d = Live2D 皮）
UI_SKIN_KEY = "UI_SKIN"
UI_SKIN_CHOICES = ("sprite", "live2d")
UI_SKIN_DEFAULT = "live2d"


def _env_skin() -> str:
    raw = _env_value(UI_SKIN_KEY).strip().lower()
    return raw if raw in UI_SKIN_CHOICES else UI_SKIN_DEFAULT


def _env_bool(key: str, default: bool = False) -> bool:
    raw = _env_value(key).strip().lower()
    if not raw:
        return default
    return raw in _TRUE_WORDS


def _ui_state() -> dict[str, Any]:
    """默认值见 UI_BOOL_DEFAULTS：没写进 .env 的键按各自默认走（触摸互动默认开）。

    skin 是枚举不是布尔，单独合并进来（没写 / 写了非法值都回落 live2d）。
    """
    state: dict[str, Any] = {
        name: _env_bool(env_key, UI_BOOL_DEFAULTS.get(name, False))
        for name, env_key in UI_BOOL_KEYS.items()
    }
    state["skin"] = _env_skin()
    return state


def _llm_state() -> dict[str, Any]:
    provider = _current_provider()
    spec = PROVIDERS[provider]
    # 面板上显示的是配置文件里怎么写的，运行模式才是此刻真会怎么走
    base_url = _env_value("LLM_BASE_URL") or spec["base_url"]
    model = _env_value("LLM_MODEL") or spec["model"]
    key = _env_value("LLM_API_KEY")
    local = provider == "ollama" or any(h in base_url for h in _LOCAL_HOSTS)

    hint = ""
    try:
        import llm_client

        llm_client.refresh_config()
        hint = llm_client.diagnose()["hint"]
    except Exception as exc:                      # noqa: BLE001 诊断失败不影响面板显示
        hint = "诊断失败：%s" % exc

    return {
        "provider": provider,
        "providers": [{"id": k, **v} for k, v in PROVIDERS.items()],
        "base_url": base_url,
        "model": model,
        "tiers": OLLAMA_TIERS if provider == "ollama" else [],
        "key_set": bool(key),
        "key_mask": _mask(key),
        "key_len": len(key),
        "mode": "real" if (local or key) else "mock",
        "local": local,
        "hint": hint,
        "env_file": str(ENV_PATH),
        "env_exists": ENV_PATH.is_file(),
    }


@router.get("")
def get_settings() -> dict[str, Any]:
    return {
        "llm": _llm_state(),
        "models": _models(),
        "persona": _persona_state(),
        "ui": _ui_state(),
    }


# --------------------------------------------------------------------------- #
# 界面开关读写（不需要重启：前端拿到结果立刻切 class，后端只是记账）
# --------------------------------------------------------------------------- #

class UiSettings(BaseModel):
    show_stat_panel: bool | None = None
    touch_interactive: bool | None = None
    skin: str | None = Field(None, max_length=16)   # "sprite" | "live2d"


@router.get("/ui")
def get_ui() -> dict[str, Any]:
    return {"ok": True, "ui": _ui_state()}


@router.post("/ui")
def save_ui(body: UiSettings) -> dict[str, Any]:
    updates: dict[str, str] = {}
    if body.show_stat_panel is not None:
        updates[UI_BOOL_KEYS["show_stat_panel"]] = "1" if body.show_stat_panel else "0"
    if body.touch_interactive is not None:
        updates[UI_BOOL_KEYS["touch_interactive"]] = "1" if body.touch_interactive else "0"
    if body.skin is not None:
        skin = body.skin.strip().lower()
        if skin not in UI_SKIN_CHOICES:
            raise HTTPException(400, "skin 只能是 %s" % " / ".join(UI_SKIN_CHOICES))
        updates[UI_SKIN_KEY] = skin
    if not updates:
        raise HTTPException(400, "没有需要保存的界面开关")

    try:
        _write_env(updates)
    except OSError as exc:
        raise HTTPException(500, "写入 .env 失败：%s" % exc) from exc

    # 这两个键只有前端读，不用重载 env_loader / llm_client，改完即时可见
    return {"ok": True, "restart_required": False, "ui": _ui_state()}


# --------------------------------------------------------------------------- #
# 保存
# --------------------------------------------------------------------------- #

class LlmSettings(BaseModel):
    provider: str = Field(..., max_length=32)
    base_url: str = Field("", max_length=200)
    model: str = Field("", max_length=80)
    api_key: str = Field("", max_length=160)      # 空 = 不改（用户没重新输入）


@router.post("/llm")
def save_llm(body: LlmSettings) -> dict[str, Any]:
    provider = body.provider.strip().lower()
    if provider not in PROVIDERS:
        raise HTTPException(400, "未知的提供商")

    spec = PROVIDERS[provider]
    base_url = (body.base_url or spec["base_url"]).strip().rstrip("/")
    model = (body.model or spec["model"]).strip()
    api_key = body.api_key.strip()

    errors: dict[str, str] = {}
    url_err = _check_url(base_url, provider)
    if url_err:
        errors["base_url"] = url_err
    model_err = _check_model(model)
    if model_err:
        errors["model"] = model_err

    # 云端必须有 Key：新输入的优先，没有就用 .env 里已经存着的
    old_key = _env_value("LLM_API_KEY")
    if spec["needs_key"]:
        key_to_check = api_key or old_key
        key_err = _check_key(key_to_check)
        if key_err:
            errors["api_key"] = key_err
    elif api_key:
        # 本地模式顺手填了 Key 也不报错，但没必要，直接忽略
        api_key = ""

    if errors:
        raise HTTPException(status_code=400, detail={"errors": errors})

    updates = {
        "LLM_PROVIDER": provider,
        "LLM_BASE_URL": base_url,
        "LLM_MODEL": model,
    }
    if spec["needs_key"] and api_key:
        updates["LLM_API_KEY"] = api_key

    try:
        _write_env(updates)
    except OSError as exc:
        raise HTTPException(500, "写入 .env 失败：%s" % exc) from exc

    import env_loader
    import llm_client

    try:
        env_loader.load_env(reload=True)
    except Exception as exc:                      # noqa: BLE001 重载失败不该让保存报错
        print("[settings] 重载 .env 失败：%s" % exc)
    llm_client.refresh_config()

    return {"ok": True, "restart_required": False, "llm": _llm_state()}


class PersonaBody(BaseModel):
    text: str = Field(..., max_length=20000)


@router.post("/persona")
def save_persona(body: PersonaBody) -> dict[str, Any]:
    text = body.text.replace("\r\n", "\n").strip()
    if len(text) < 20:
        raise HTTPException(400, "人设太短了（至少 20 个字，否则她就没有性格了）")
    if len(text) > 20000:
        raise HTTPException(400, "人设太长了（上限 20000 字）")

    _backup_persona()
    try:
        PERSONA_FILE.write_text(text + "\n", encoding="utf-8")
    except OSError as exc:
        raise HTTPException(500, "写入人设文件失败：%s" % exc) from exc
    return {"ok": True, "persona": _persona_state()}


@router.post("/persona/reset")
def reset_persona() -> dict[str, Any]:
    """恢复默认 = 删掉 PERSONA_LOAD.txt（程序会回落到 prompt_engine.DEFAULT_PERSONA），
    删之前一定先备份，免得把主人写好的灵魂弄丢。"""
    backup = _backup_persona()
    if PERSONA_FILE.is_file():
        try:
            PERSONA_FILE.unlink()
        except OSError as exc:
            raise HTTPException(500, "删除人设文件失败：%s" % exc) from exc
    return {"ok": True, "backup": str(backup) if backup else None, "persona": _persona_state()}


def _backup_persona() -> Path | None:
    if not PERSONA_FILE.is_file():
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = PERSONA_FILE.with_name("%s.bak.%s" % (PERSONA_FILE.name, stamp))
    try:
        backup.write_bytes(PERSONA_FILE.read_bytes())
        return backup
    except OSError:
        return None


class ProbeBody(BaseModel):
    base_url: str = ""


@router.post("/ollama/probe")
def ollama_probe(body: ProbeBody) -> dict[str, Any]:
    """一键检测本地环境：只读探测，不写任何文件。"""
    base_url = (body.base_url or "").strip() or _env_value("LLM_BASE_URL") or PROVIDERS["ollama"]["base_url"]
    return probe_ollama(base_url)


class PullBody(BaseModel):
    model: str = ""


@router.post("/ollama/pull")
async def ollama_pull(body: PullBody) -> dict[str, Any]:
    """开始下载（立刻返回；进度用 GET /ollama/pull 读）。"""
    global _PULL_TASK
    model = (body.model or "").strip()
    err = _check_model(model)
    if err:
        raise HTTPException(400, detail={"errors": {"model": err}})
    if _PULL["status"] in ("running", "starting"):
        if _PULL["model"] == model:
            return {"ok": True, "already": True, "pull": _pull_public()}
        raise HTTPException(409, detail={"errors": {
            "model": "正在下载 %s，先取消再换别的" % _PULL["model"]}})

    _PULL.update(model=model, status="starting", pct=0, done="", total="",
                 speed="", line="", error="", started_at=time.time())
    _PULL_TASK = asyncio.create_task(_run_pull(model))
    # 任务里出错也别把异常吞进日志黑洞
    _PULL_TASK.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
    return {"ok": True, "pull": _pull_public()}


@router.get("/ollama/pull")
def ollama_pull_state() -> dict[str, Any]:
    return {"pull": _pull_public()}


@router.post("/ollama/cancel")
async def ollama_cancel() -> dict[str, Any]:
    """取消下载：先 terminate，2 秒不退就 kill。"""
    proc = _PULL_PROC
    if _PULL["status"] not in ("running", "starting") and proc is None:
        return {"ok": True, "pull": _pull_public()}
    _PULL["status"] = "cancelled"
    if proc is not None:
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
    if _PULL_TASK is not None and not _PULL_TASK.done():
        _PULL_TASK.cancel()
    _PULL.update(status="cancelled", speed="")
    return {"ok": True, "pull": _pull_public()}


@router.get("/models")
def list_models() -> dict[str, Any]:
    return {"models": _models()}
