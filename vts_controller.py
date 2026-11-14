"""vts_controller.py — 用 VTube Studio 官方 WebSocket API 驱动 Live2D 模型动作。

链路：
    prompt_engine 给出的 emotion / action
        → EMOTION_HOTKEYS / ACTION_HOTKEYS 查出热键名
        → 和 VTS 里真实存在的热键列表对齐（容忍大小写/空格/下划线差异）
        → HotkeyTriggerRequest 触发

协议要点（VTS 插件 API，默认 ws://127.0.0.1:8001，每个请求都要带
apiName="VTubeStudioPublicAPI" + apiVersion="1.0" + messageType + data）：
    1. AuthenticationTokenRequest  → VTS 弹窗问"允许吗"，点 Allow 后回 token
    2. AuthenticationRequest       → 用 token 换本会话的认证（token 可复用，存本地 json）
    3. HotkeysInCurrentModelRequest→ 列出当前模型的热键（含 hotkeyID / name）
    4. HotkeyTriggerRequest        → {"hotkeyID": ...} 触发动作

【第一次运行怎么点"允许"】
    a. 打开 VTube Studio，先加载模型（模型没加载时热键列表是空的）。
    b. VTS 主设置页里打开 "Allow Plugin API access"（允许插件访问 API），
       端口默认 8001，别被别的程序占用。
    c. 运行 python vts_controller.py —— VTS 窗口里会弹授权对话框，点 "Allow"。
       token 会写进 vts_token.json，以后不再问；用户在 VTS 里撤销授权后需删掉它重来。
    d. 热键本身要预先在 VTS 的 "Hotkeys" 页建好，名字与
       prompt_engine.EMOTION_HOTKEYS / ACTION_HOTKEYS 对齐（或改那两个字典）。

只和本机 127.0.0.1 上的 VTS 通信，不发起任何外部网络请求。

用法：
    python vts_controller.py                    # 连接 + 认证 + 随机触发两个热键
    python vts_controller.py --list             # 只看热键，不触发
    python vts_controller.py --demo happy nod   # 指定情绪/动作跑一次

环境变量（都有默认值）：
    VTS_URL         默认 ws://127.0.0.1:8001
    VTS_TOKEN_FILE  默认 本文件同目录/vts_token.json
    VTS_PLUGIN_NAME 默认 DeepSeekHarnessPet
"""

from __future__ import annotations

import json
import os
import random
import socket
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import websocket  # websocket-client：同步 API，配 FastAPI 的线程池很顺

from prompt_engine import (
    ACTION_HOTKEYS,
    EMOTION_HOTKEYS,
    canonical_action,
    canonical_emotion,
)

DEFAULT_URL = "ws://127.0.0.1:8001"
API_NAME = "VTubeStudioPublicAPI"
API_VERSION = "1.0"
TOKEN_FILE = Path(os.environ.get("VTS_TOKEN_FILE") or Path(__file__).with_name("vts_token.json"))
PLUGIN_NAME = os.environ.get("VTS_PLUGIN_NAME", "DeepSeekHarnessPet")  # VTS 要求 3~32 字符


# --------------------------------------------------------------------------- #
# 异常：分三类，上层才好决定是"提示用户"还是"重试"
# --------------------------------------------------------------------------- #
class VTSUnavailable(ConnectionError):
    """连不上，或连上但被拒（VTS 没开、端口错、没允许插件 API）。"""


class VTSTimeout(RuntimeError):
    """连上了，但等回复超时。"""


class VTSError(RuntimeError):
    """VTS 明确回了一个 APIError。"""

    def __init__(self, error_id: Any, message: str):
        super().__init__(f"[{error_id}] {message}")
        self.error_id = error_id
        self.message = message


# --------------------------------------------------------------------------- #
# 主控制器
# --------------------------------------------------------------------------- #
class VTSController:
    """一个连接、一个 token、一次认证；断线时有限次重连，绝不无限循环。"""

    def __init__(
        self,
        url: str | None = None,
        token_file: str | Path | None = None,
        plugin_name: str = PLUGIN_NAME,
        developer: str = "local",
        connect_timeout: float = 3.0,
        reply_timeout: float = 5.0,
        max_reconnects: int = 1,
    ) -> None:
        self.url = url or os.environ.get("VTS_URL", DEFAULT_URL)
        self.token_file = Path(token_file or TOKEN_FILE)
        self.plugin_name = plugin_name
        self.developer = developer
        self.connect_timeout = connect_timeout
        self.reply_timeout = reply_timeout
        self.max_reconnects = max_reconnects

        self.ws: websocket.WebSocket | None = None
        self.token: str | None = None
        self.authenticated = False
        self._hotkey_cache: list[dict] | None = None
        self.model_name: str | None = None

    # ---------------- 连接 ----------------
    def connect(self) -> "VTSController":
        """建 WebSocket 连接。失败抛 VTSUnavailable，绝不卡住。"""
        self.close()
        try:
            # http_no_proxy：防止系统代理把 127.0.0.1 也劫走，本地连接最常见的坑
            self.ws = websocket.create_connection(
                self.url,
                timeout=self.connect_timeout,
                enable_multithread=True,
                suppress_origin=True,
                http_no_proxy=["127.0.0.1", "localhost", "::1"],
            )
        except websocket.WebSocketBadStatusException as exc:
            raise VTSUnavailable(
                f"VTS 拒了连接（HTTP {exc.status_code}）。"
                "多半是没在 VTS 设置里打开 Allow Plugin API access，或端口被别的程序占着。"
            ) from exc
        except (ConnectionRefusedError, socket.timeout, OSError) as exc:
            raise VTSUnavailable(f"连不上 {self.url}（{type(exc).__name__}: {exc}）") from exc
        except websocket.WebSocketException as exc:
            raise VTSUnavailable(f"WebSocket 握手失败：{exc}") from exc
        return self

    def close(self) -> None:
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:  # 关连接时的异常没有处理价值
                pass
        self.ws = None
        self.authenticated = False
        self._hotkey_cache = None
        self.model_name = None

    def __enter__(self) -> "VTSController":
        self.connect()
        self.authenticate()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # ---------------- 收发 ----------------
    def _send(self, message_type: str, data: dict | None = None) -> str:
        if self.ws is None:
            raise VTSUnavailable("还没连接，先 connect()")
        request_id = uuid.uuid4().hex[:16]
        payload = {
            "apiName": API_NAME,
            "apiVersion": API_VERSION,
            "requestID": request_id,
            "messageType": message_type,
            "data": data or {},
        }
        try:
            self.ws.send(json.dumps(payload, ensure_ascii=False))
        except (websocket.WebSocketException, OSError) as exc:
            raise VTSUnavailable(f"发送失败，连接可能已断：{exc}") from exc
        return request_id

    def _recv(self, timeout: float | None = None) -> dict:
        if self.ws is None:
            raise VTSUnavailable("还没连接，先 connect()")
        self.ws.settimeout(timeout if timeout is not None else self.reply_timeout)
        try:
            raw = self.ws.recv()
        except socket.timeout as exc:
            raise VTSTimeout("等 VTS 回复超时") from exc
        except (websocket.WebSocketException, OSError) as exc:
            raise VTSUnavailable(f"接收失败，连接可能已断：{exc}") from exc
        if not raw:
            raise VTSUnavailable("VTS 关闭了连接")
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise VTSTimeout(f"收到非 JSON 消息：{str(raw)[:120]!r}") from exc
        if not isinstance(msg, dict):
            raise VTSTimeout(f"收到意外消息：{str(msg)[:120]!r}")
        return msg

    def request(self, message_type: str, expect: str, data: dict | None = None,
                timeout: float | None = None) -> dict:
        """发一个请求，跳过中途的广播/事件消息，直到拿到 expect 类型。"""
        request_id = self._send(message_type, data)
        deadline = time.monotonic() + (timeout if timeout is not None else self.reply_timeout)
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise VTSTimeout(f"等 {expect} 超时（VTS 可能正在加载模型或卡住）")
            msg = self._recv(left)
            kind = msg.get("messageType") or ""
            if kind == "APIError":
                body = msg.get("data") or {}
                raise VTSError(body.get("errorID"), body.get("message") or "unknown")
            if kind == expect:
                return msg.get("data") or {}
            if msg.get("requestID") == request_id:
                # 用同一 requestID 回了别的类型，说明版本/protocol 不符
                raise VTSTimeout(f"期望 {expect}，实际收到 {kind}（API 版本不匹配？）")
            # 其他广播/事件直接跳过

    # ---------------- 鉴权 ----------------
    def _load_token(self) -> str | None:
        try:
            return json.loads(self.token_file.read_text(encoding="utf-8")).get("authenticationToken")
        except (OSError, json.JSONDecodeError):
            return None

    def _save_token(self, token: str) -> None:
        try:
            self.token_file.write_text(
                json.dumps({"authenticationToken": token, "savedAt": int(time.time())},
                           ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError as exc:  # 存不下也能用，只是下次还要点一次 Allow
            print(f"[warn] token 存不进 {self.token_file}：{exc}", file=sys.stderr)

    def _request_token(self) -> str:
        """首次/换 token：VTS 会弹窗，用户需要在窗口里点 Allow。"""
        data = self.request(
            "AuthenticationTokenRequest",
            "AuthenticationTokenResponse",
            {"pluginName": self.plugin_name, "pluginDeveloper": self.developer},
            timeout=max(self.reply_timeout, 30.0),  # 留足人手点 Allow 的时间
        )
        token = data.get("authenticationToken")
        if not token:
            raise VTSError(data.get("errorID"), data.get("message") or "没拿到 token（点了拒绝？）")
        self._save_token(token)
        return token

    def _auth_with(self, token: str) -> dict:
        return self.request(
            "AuthenticationRequest",
            "AuthenticationResponse",
            {
                # pluginName / pluginDeveloper 必须与申请 token 时一字不差
                "pluginName": self.plugin_name,
                "pluginDeveloper": self.developer,
                "authenticationToken": token,
            },
        )

    def authenticate(self, force_new_token: bool = False, interactive: bool = True) -> dict:
        """优先用本地 token；失效且 interactive 才去申请新 token（会弹窗）。"""
        token = None if force_new_token else self._load_token()
        if token:
            try:
                data = self._auth_with(token)
            except VTSError as exc:
                # 授权被撤销时 VTS 可能直接甩 APIError(50)，等同于"token 作废"
                data = {"authenticated": False, "reason": exc.message}
            if data.get("authenticated"):
                self.token, self.authenticated = token, True
                return data
            if not interactive:
                raise VTSUnavailable(f"token 失效：{data.get('reason') or '未授权'}")

        self.token = self._request_token()
        data = self._auth_with(self.token)
        if not data.get("authenticated"):
            raise VTSError(None, f"认证失败：{data.get('reason') or '未知原因'}")
        self.authenticated = True
        return data

    # ---------------- 热键 ----------------
    def list_hotkeys(self, refresh: bool = False) -> list[dict]:
        """当前模型的热键列表。无热键/没加载模型时返回空列表，不报错。"""
        if self._hotkey_cache is None or refresh:
            data = self.request("HotkeysInCurrentModelRequest", "HotkeysInCurrentModelResponse")
            self._hotkey_cache = data.get("availableHotkeys") or []
            self.model_name = data.get("modelName")
        return self._hotkey_cache

    def trigger_hotkey(self, hotkey_id: str) -> dict:
        """按 hotkeyID 触发热键（VTS 也接受热键名，且大小写不敏感）。"""
        if not hotkey_id:
            raise ValueError("hotkey_id 不能为空")
        return self.request("HotkeyTriggerRequest", "HotkeyTriggerResponse", {"hotkeyID": hotkey_id})

    @staticmethod
    def match_hotkey(wanted: str, available: list[dict]) -> dict | None:
        """把 prompt_engine 里的占位名对齐到 VTS 里真实存在的热键。

        顺序：完全一致 → 忽略大小写 → 忽略空格/下划线/连字符 → 子串包含。
        这样 "happy"、"Emotion_Happy"、"emotion happy" 都能命中同一个热键。
        """
        if not wanted:
            return None

        def norm(s: str) -> str:
            return s.lower().replace(" ", "").replace("_", "").replace("-", "")

        by_name = {h.get("name", ""): h for h in available}
        if wanted in by_name:
            return by_name[wanted]
        target = norm(wanted)
        for h in available:
            if norm(h.get("name", "")) == target:
                return h
        for h in available:
            name = norm(h.get("name", ""))
            if name and (name in target or target in name):
                return h
        return None

    def execute_action(
        self,
        emotion: str | None = None,
        action: str | None = None,
        available: list[dict] | None = None,
        strict: bool = False,
    ) -> dict:
        """情绪/动作标签 → 触发热键。缺热键就跳过不炸（除非 strict=True）。

        返回 {"triggered": [...], "skipped": [...], "failed": [...]}，方便上层记日志。
        """
        result: dict[str, list] = {"triggered": [], "skipped": [], "failed": []}
        if available is None:
            available = self.list_hotkeys()

        plan: list[tuple[str, str]] = []
        if emotion:
            key = canonical_emotion(emotion)
            plan.append(("emotion", EMOTION_HOTKEYS.get(key, "")))
        if action:
            key = canonical_action(action)
            name = ACTION_HOTKEYS.get(key, "")
            if name:  # action="none" 名字为空，表示"不做动作"，正常跳过
                plan.append(("action", name))

        if not plan:
            result["skipped"].append({"kind": "all", "wanted": "",
                                      "reason": "既没给情绪也没给动作"})
            return result

        for kind, wanted in plan:
            hit = self.match_hotkey(wanted, available)
            if hit is None:
                reason = (
                    f"prompt_engine 里没有 {kind} 对应的热键名" if not wanted
                    else f"VTS 里没有与 {wanted!r} 匹配的热键"
                )
                result["skipped"].append({"kind": kind, "wanted": wanted, "reason": reason})
                if strict:
                    raise VTSError(None, reason)
                continue
            try:
                data = self._trigger_with_reconnect(hit.get("hotkeyID", ""))
                result["triggered"].append({"kind": kind, "hotkey": hit.get("name"), "data": data})
            except (VTSError, VTSUnavailable, VTSTimeout) as exc:
                result["failed"].append({"kind": kind, "hotkey": hit.get("name"), "error": str(exc)})
                if strict:
                    raise
        return result

    def _trigger_with_reconnect(self, hotkey_id: str) -> dict:
        """断线就重连一次再试，仍失败就抛出去——不做无限重试。"""
        attempts = 0
        while True:
            try:
                return self.trigger_hotkey(hotkey_id)
            except VTSUnavailable:
                if attempts >= self.max_reconnects:
                    raise
                attempts += 1
                print("[vts] 连接断了，重连一次…", file=sys.stderr)
                self.connect()
                self.authenticate()

    # ---------------- 调试 ----------------
    def api_state(self) -> dict:
        return self.request("APIStateRequest", "APIStateResponse")


# --------------------------------------------------------------------------- #
# 命令行自测
# --------------------------------------------------------------------------- #
def print_setup_help() -> None:
    print(
        """
这不算失败，只是 VTS 不在。几步就能连上：

  1. 打开 VTube Studio 并加载模型（模型没加载时热键列表是空的）。
  2. VTS 主设置页打开 "Allow Plugin API access"，确认端口是 8001（默认）。
  3. 重新运行本脚本；VTS 会弹授权窗口，点 "Allow"。

热键要先在 VTS 的 Hotkeys 页里建好：
  Emotion_Happy / Emotion_Sad / Emotion_Angry / Action_Nod / Action_ShakeHead …
名字不用一字不差——match_hotkey() 会忽略大小写和空格/下划线，
但最好还是和 prompt_engine.py 里那两个字典对齐。
"""
    )


def main(argv: list[str]) -> int:
    args = [a for a in argv[1:] if not a.startswith("-")]
    only_list = "--list" in argv

    print("=" * 66)
    print(f"VTS 地址：{os.environ.get('VTS_URL', DEFAULT_URL)}")
    print(f"token 文件：{TOKEN_FILE}")
    print("=" * 66)

    ctrl = VTSController()
    try:
        ctrl.connect()
    except VTSUnavailable as exc:
        print(f"\n[!] {exc}")
        print_setup_help()
        return 0  # 优雅退出：环境没准备好不是错误

    try:
        data = ctrl.authenticate()
        print(f"\n✅ 已认证：{data.get('reason') or 'ok'}")

        hotkeys = ctrl.list_hotkeys(refresh=True)
        print(f"\n模型：{ctrl.model_name or '(未加载)'}　热键 {len(hotkeys)} 个：")
        for h in hotkeys:
            print(f"  · {str(h.get('name')):<28} id={h.get('hotkeyID')}  type={h.get('type')}")

        if only_list:
            return 0

        if not hotkeys:
            print("\n[!] 热键列表是空的：先在 VTS 的 Hotkeys 页里建几个。")
            print_setup_help()
            return 0

        # 用例 1：随机触发两个热键（优先情绪/动作类）
        pool = [h for h in hotkeys
                if h.get("name") in set(EMOTION_HOTKEYS.values()) | set(ACTION_HOTKEYS.values())]
        pool = pool or hotkeys
        print("\n—— 随机触发两个热键 ——")
        for h in random.sample(pool, k=min(2, len(pool))):
            resp = ctrl.trigger_hotkey(h.get("hotkeyID", ""))
            print(f"  {h.get('name')} → {resp}")

        # 用例 2：走 execute_action 适配器（第二步的情绪标签直接驱动动作）
        emo = args[0] if args else random.choice(sorted(EMOTION_HOTKEYS))
        act = args[1] if len(args) > 1 else "nod"
        print(f"\n—— execute_action(emotion={emo!r}, action={act!r}) ——")
        out = ctrl.execute_action(emo, act, available=hotkeys)
        for item in out["triggered"]:
            print(f"  ✓ {item['kind']}: {item['hotkey']}")
        for item in out["skipped"]:
            print(f"  – 跳过 {item['kind']}: {item['reason']}")
        for item in out["failed"]:
            print(f"  ✗ 失败 {item['kind']}: {item['error']}")
        return 0
    except VTSError as exc:
        print(f"\n[!] VTS 回了错误：{exc}")
        print("    授权可能被撤销了 → 删掉 vts_token.json 后重新运行。")
        return 1
    except VTSTimeout as exc:
        print(f"\n[!] 超时：{exc}")
        return 1
    except VTSUnavailable as exc:
        print(f"\n[!] 连接中断：{exc}")
        return 1
    finally:
        ctrl.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
