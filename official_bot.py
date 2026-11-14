#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""official_bot.py —— 腾讯官方 QQ Bot（开放平台 v2）通道。

官方通道和 NapCat 完全是两套东西：NapCat 是本机跑一个"假客户端"，官方是
平台把事件 POST 给你，靠 Ed25519 签名证明"这请求真是腾讯发的"。所以这里的
核心不是消息格式，是**验签**。

三个必须踩准的点（都是文档里没写清楚、错了就调不通的）：

1. 验签用的是**原始 body 字节**：签名体是 `X-Signature-Timestamp + raw_body`。
   只要中途重新序列化（哪怕是 json.loads 再 dumps），字节一变验签就挂。
   所以路由层必须先 `await request.body()` 再解析。

2. seed 是 BotSecret "自我复制"到 32 字节：`secret` 太短就 `secret*2` 直到够长，
   截前 32 字节当 Ed25519 seed。不是对 secret 做 hash。

3. 配置回调地址时平台会先发 `op=13` 的验证事件，必须回
   `{"plain_token": ..., "signature": hex(ed25519_sign(event_ts + plain_token))}`。
   不回这一步，地址根本保存不了。

被动回复：官方对"主动推送"有条数限制，对"被动回复"（带 msg_id、5 分钟内）
不收额度。所以发消息一律带上触发那条消息的 id，这既合规也更省钱。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import httpx
from nacl.signing import SigningKey, VerifyKey

from guard import Inbound

DEFAULT_API_BASE = "https://api.sgroup.qq.com"
DEFAULT_TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"

SIG_HEADER = "X-Signature-Ed25519"
TS_HEADER = "X-Signature-Timestamp"

# 允许的群聊 / 单聊事件
GROUP_EVENT = "GROUP_AT_MESSAGE_CREATE"
C2C_EVENT = "C2C_MESSAGE_CREATE"
VALIDATION_OP = 13
DISPATCH_OP = 0


class OfficialError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# 签名
# --------------------------------------------------------------------------- #
def derive_seed(secret: str) -> bytes:
    """BotSecret → 32 字节 Ed25519 seed（不足则自我重复）。"""
    if not secret:
        raise OfficialError("BotSecret 为空")
    seed = secret
    while len(seed) < 32:
        seed = seed * 2
    return seed[:32].encode("utf-8")


def _signing_key(secret: str) -> SigningKey:
    return SigningKey(derive_seed(secret))


def verify_signature(secret: str, timestamp: str, body: bytes, signature_hex: str) -> bool:
    """校验回调请求。任何一项缺失/格式不对都算失败（安全默认拒绝）。"""
    if not secret or not timestamp or not signature_hex:
        return False
    try:
        signature = bytes.fromhex(signature_hex.strip())
    except ValueError:
        return False
    if len(signature) != 64:
        return False
    try:
        pubkey = VerifyKey(bytes(_signing_key(secret).verify_key))
        pubkey.verify(timestamp.encode("utf-8") + body, signature)
        return True
    except Exception:                       # noqa: BLE001  验签失败一律 False
        return False


def build_validation_response(secret: str, plain_token: str, event_ts: str) -> dict[str, str]:
    """回应回调地址验证（op=13）。"""
    key = _signing_key(secret)
    signature = key.sign(f"{event_ts}{plain_token}".encode("utf-8")).signature.hex()
    return {"plain_token": plain_token, "signature": signature}


# --------------------------------------------------------------------------- #
# access_token（官方要求先换 token，2 小时过期）
# --------------------------------------------------------------------------- #
class AccessTokenStore:
    def __init__(self, app_id: str, app_secret: str, token_url: str = DEFAULT_TOKEN_URL):
        self.app_id = app_id
        self.app_secret = app_secret
        self.token_url = token_url
        self._token: str | None = None
        self._expires_at: float = 0.0
        self._lock = asyncio.Lock()

    async def get(self, client: httpx.AsyncClient) -> str:
        async with self._lock:
            if self._token and time.time() < self._expires_at:
                return self._token
            if not self.app_id or not self.app_secret:
                raise OfficialError("缺少 OFFICIAL_APP_ID / OFFICIAL_APP_SECRET")
            resp = await client.post(
                self.token_url,
                json={"appId": self.app_id, "clientSecret": self.app_secret},
                timeout=10.0,
            )
            try:
                body = resp.json()
            except ValueError as exc:
                raise OfficialError(f"取 token 失败：HTTP {resp.status_code}") from exc
            token = body.get("access_token")
            if not token:
                raise OfficialError(f"取 token 失败：code={body.get('code')} msg={body.get('message')}")
            expires_in = float(body.get("expires_in") or 7200)
            self._token = str(token)
            self._expires_at = time.time() + max(60.0, expires_in - 60.0)  # 提前 1 分钟刷新
            return self._token

    def invalidate(self) -> None:
        self._token = None
        self._expires_at = 0.0


# --------------------------------------------------------------------------- #
# 发消息
# --------------------------------------------------------------------------- #
@dataclass
class OfficialConfig:
    app_id: str
    app_secret: str
    api_base: str = DEFAULT_API_BASE
    token_url: str = DEFAULT_TOKEN_URL


class OfficialClient:
    def __init__(self, config: OfficialConfig, client: httpx.AsyncClient):
        self.config = config
        self.client = client
        self.tokens = AccessTokenStore(config.app_id, config.app_secret, config.token_url)

    async def send_text(
        self,
        chat_type: str,
        open_id: str,
        text: str,
        msg_id: str | None = None,
    ) -> str | None:
        """发一条纯文本。msg_id 是触发消息的 id → 走被动回复，不占主动推送额度。"""
        token = await self.tokens.get(self.client)
        if chat_type == "group":
            url = f"{self.config.api_base}/v2/groups/{open_id}/messages"
        else:
            url = f"{self.config.api_base}/v2/users/{open_id}/messages"

        payload: dict[str, Any] = {"content": text, "msg_type": 0}
        if msg_id:
            payload["msg_id"] = msg_id
            payload["msg_seq"] = 1          # 同一条消息只回一次，序号固定 1

        headers = {"Authorization": f"QQBot {token}"}
        resp = await self.client.post(url, json=payload, headers=headers, timeout=10.0)
        try:
            body = resp.json()
        except ValueError as exc:
            raise OfficialError(f"发送失败：HTTP {resp.status_code} 非 JSON") from exc

        if resp.status_code == 401:
            self.tokens.invalidate()        # token 失效：下次重取
            raise OfficialError("access_token 失效（401）")
        if resp.status_code >= 400 or body.get("code"):
            raise OfficialError(
                f"发送失败：HTTP {resp.status_code} code={body.get('code')} "
                f"msg={body.get('message')}"
            )
        return str(body.get("id") or "") or None


# --------------------------------------------------------------------------- #
# 事件解析
# --------------------------------------------------------------------------- #
def parse_event(payload: dict) -> Inbound | None:
    """官方事件 → Inbound。只认群 @ 和单聊，其余（频道/成员变动等）安静跳过。

    注意：官方群的机器人**只会收到 @ 它的消息**，所以 group 事件天然 addressed。
    """
    event_type = payload.get("t")
    data = payload.get("d") or {}
    if not isinstance(data, dict):
        return None

    author = data.get("author") or {}
    text = str(data.get("content") or "").strip()
    if not text:
        return None                          # 纯图片/纯表情：官方给的 content 为空

    message_id = str(data.get("id") or "")

    if event_type == GROUP_EVENT:
        group_openid = str(data.get("group_openid") or "")
        if not group_openid:
            return None
        return Inbound(
            provider="official",
            chat_type="group",
            chat_id=group_openid,
            user_id=str(author.get("member_openid") or author.get("id") or ""),
            message_id=message_id,
            text=text[:500],
            nickname=str(author.get("username") or "群友"),
            addressed=True,
        )

    if event_type == C2C_EVENT:
        open_id = str(author.get("user_openid") or author.get("id") or "")
        if not open_id:
            return None
        return Inbound(
            provider="official",
            chat_type="private",
            chat_id=open_id,
            user_id=open_id,
            message_id=message_id,
            text=text[:500],
            nickname=str(author.get("username") or "主人"),
            addressed=True,
        )

    return None
