"""test_official.py —— 官方 QQ Bot 通道 + 统一安检 + 日志脱敏的测试。

不需要真实 Bot、不需要真腾讯服务器：
  · 假官方 API（换 token + 发消息）
  · 用真实 Ed25519 签名伪造"腾讯发来的请求"（签名算法与官方文档一致）

覆盖：回调地址验证(op=13)、验签通过/失败/篡改、签名预言机防护、
      群/私聊发送格式（被动回复 msg_id）、provider 开关、幂等命名空间、
      token 缓存复用、日志脱敏。

    python test_official.py
"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from compat import ensure_utf8_console

ensure_utf8_console()


sys.path.insert(0, str(Path(__file__).parent))

APP_SECRET = "TestSecret1234567890ABCDEF"
APP_ID = "102030405"
TMP = Path(tempfile.mkdtemp(prefix="pet_official_test_"))

SENT: list[dict] = []
TOKEN_CALLS: list[int] = []
LOCK = threading.Lock()


class FakeOfficialAPI(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        body = json.loads(raw.decode("utf-8") or "{}")

        if self.path.endswith("/getAppAccessToken"):
            with LOCK:
                TOKEN_CALLS.append(1)
            out = {"access_token": "fake-access-token-123", "expires_in": "7200"}
        else:
            with LOCK:
                SENT.append({"path": self.path, "body": body,
                             "auth": self.headers.get("Authorization", "")})
            out = {"id": f"out_{len(SENT)}", "timestamp": int(time.time())}

        data = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        pass


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_server(port: int, timeout: float = 3.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError("假官方 API 没起来")


PORT = free_port()
SERVER = ThreadingHTTPServer(("127.0.0.1", PORT), FakeOfficialAPI)
SERVER.daemon_threads = True
threading.Thread(target=SERVER.serve_forever, daemon=True).start()
wait_server(PORT)

os.environ.update({
    "PET_SKIP_DOTENV": "1",            # 不读本机 .env：测试结果跟跑在哪台机器无关
    "BOT_PROVIDER": "both",
    "LLM_API_KEY": "",
    "PET_SELF_ID": "1000000001",
    "PET_NAMES": "鲸娘,鲸鲸",
    "PET_GROUP_MODE": "mention",
    "PET_ALLOWED_GROUPS": "",
    "PET_ALLOWED_PRIVATE": "",
    "PET_MIN_INTERVAL": "0",
    "PET_MAX_PER_MINUTE": "50",
    "PET_STATE_DB": str(TMP / "state.db"),
    "PET_DEDUP_DB": str(TMP / "seen.db"),
    "PET_VTS_ENABLED": "0",
    "VTS_URL": "ws://127.0.0.1:65533",
    "OFFICIAL_APP_ID": APP_ID,
    "OFFICIAL_APP_SECRET": APP_SECRET,
    "OFFICIAL_API_BASE": f"http://127.0.0.1:{PORT}",
    "OFFICIAL_TOKEN_URL": f"http://127.0.0.1:{PORT}/app/getAppAccessToken",
})

import main  # noqa: E402
import official_bot  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from nacl.signing import SigningKey, VerifyKey  # noqa: E402
from privacy import sanitize_log  # noqa: E402


def sign_body(secret: str, timestamp: str, body: bytes) -> str:
    key = SigningKey(official_bot.derive_seed(secret))
    return key.sign(timestamp.encode() + body).signature.hex()


def payload(event_type: str, content: str, msg_id: str, **extra) -> dict:
    data = {
        "id": msg_id,
        "content": content,
        "timestamp": "2026-11-12T13:40:00+08:00",
        "author": {"id": "USR_OPENID_1", "member_openid": "USR_OPENID_1", "username": "豆"},
    }
    data.update(extra)
    return {"op": 0, "s": 1, "t": event_type, "d": data}


def post_event(client: TestClient, body_dict: dict, *, secret: str = APP_SECRET,
               tamper: bytes | None = None):
    body = json.dumps(body_dict, ensure_ascii=False, separators=(",", ":")).encode()
    ts = str(int(time.time()))
    sig = sign_body(secret, ts, body)
    return client.post(
        "/official",
        content=tamper if tamper is not None else body,
        headers={"Content-Type": "application/json",
                 official_bot.SIG_HEADER: sig,
                 official_bot.TS_HEADER: ts},
    )


def sends() -> list[dict]:
    with LOCK:
        return list(SENT)


def run() -> int:
    passed = 0

    # ========== A. 脱敏函数（纯单元） ==========
    assert sanitize_log("用户 1000000002 来了") == "用户 10000*** 来了"
    assert "sk-abc***" in sanitize_log("key=sk-abcdef1234567890")
    assert "abcd***" in sanitize_log("Authorization: Bearer abcdef123456")
    assert "1725442341" in sanitize_log("ts 1725442341")     # 时间戳不遮
    # sanitize_log 只遮标识符和密钥，中文正文原样保留——所以聊天内容不能靠它，
    # 得用 safe_text（只留长度+指纹）。
    assert sanitize_log("阿巴阿巴") == "阿巴阿巴"
    from privacy import safe_text
    assert "阿巴阿巴" not in safe_text("阿巴阿巴")
    assert "#" in safe_text("阿巴阿巴")
    passed += 1
    print("✅ 1 sanitize_log：QQ 号 / sk- key / Bearer token 都掩码，时间戳豁免")

    # ========== B. 验签 ==========
    ts = "1725442341"
    body = b'{"op": 0,"d": {}, "t": "GATEWAY_EVENT_NAME"}'
    # 官方文档 DEMO 用的是另一个 secret，这里只验证"自己签的自己能验过"
    assert official_bot.verify_signature(APP_SECRET, ts, body, sign_body(APP_SECRET, ts, body))
    assert not official_bot.verify_signature(APP_SECRET, ts, body + b" ", sign_body(APP_SECRET, ts, body))
    assert not official_bot.verify_signature(APP_SECRET, ts, body, "deadbeef")
    assert not official_bot.verify_signature("", ts, body, sign_body(APP_SECRET, ts, body))
    passed += 1
    print("✅ 2 验签：正确签名通过，改 body / 坏签名 / 空 secret 一律拒绝")

    app = replace(main.cfg, dedup_db=TMP / "seen_official.db")

    # ========== C. 回调地址验证 op=13 ==========
    with TestClient(main.create_app(app)) as client:
        plain, ev_ts = "Arq0D5A61EgUu4OxUvOp", "1725442341"
        resp = client.post("/official", json={"op": 13, "d": {"plain_token": plain, "event_ts": ev_ts}})
        assert resp.status_code == 200, resp.text
        got = resp.json()
        assert got["plain_token"] == plain
        expected = VerifyKey(bytes(SigningKey(official_bot.derive_seed(APP_SECRET)).verify_key)).verify(
            f"{ev_ts}{plain}".encode(), bytes.fromhex(got["signature"])
        )
        assert expected            # 签名可被对应公钥验证
        passed += 1
        print("✅ 3 op=13 回调验证：返回的 signature 用公钥验得过")

        # 签名预言机防护：plain_token 里带 JSON 结构字符 → 拒绝
        bad = client.post("/official", json={"op": 13, "d": {"plain_token": '{"op":0}', "event_ts": ev_ts}})
        assert bad.status_code == 400, bad.text
        passed += 1
        print("✅ 4 op=13 只接受字母数字 token / 纯数字 ts（防签名预言机）")

        # ========== D. 正常群事件 ==========
        before = len(sends())
        resp = post_event(client, payload("GROUP_AT_MESSAGE_CREATE", " 鲸娘你好",
                                          "MSG_1", group_openid="GRP_OPENID_1"))
        assert resp.status_code == 200 and resp.json()["status"] == "accepted", resp.text
        out = sends()[-1]
        assert out["path"] == "/v2/groups/GRP_OPENID_1/messages", out["path"]
        assert out["body"]["msg_id"] == "MSG_1"          # 被动回复
        assert out["body"]["msg_seq"] == 1
        assert out["body"]["content"].strip()
        assert out["auth"].startswith("QQBot ")
        assert len(sends()) == before + 1
        passed += 1
        print(f"✅ 5 群消息走官方 v2 接口，被动回复 msg_id={out['body']['msg_id']}")

        # ========== E. 篡改 body ==========
        body_dict = payload("GROUP_AT_MESSAGE_CREATE", "鲸娘在吗", "MSG_2", group_openid="GRP_OPENID_1")
        body = json.dumps(body_dict, ensure_ascii=False, separators=(",", ":")).encode()
        ts2 = str(int(time.time()))
        sig = sign_body(APP_SECRET, ts2, body)
        tampered = body.replace("鲸娘在吗".encode(), "鲸娘在不在".encode())
        r = client.post("/official", content=tampered,
                        headers={official_bot.SIG_HEADER: sig, official_bot.TS_HEADER: ts2})
        assert r.status_code == 401, r.text
        passed += 1
        print("✅ 6 篡改 body 后验签失败 → 401（不解析内容）")

        # ========== F. 幂等（同 message_id 重推） ==========
        before = len(sends())
        first = post_event(client, payload("GROUP_AT_MESSAGE_CREATE", "鲸娘早", "MSG_3",
                                          group_openid="GRP_OPENID_1"))
        assert first.json()["status"] == "accepted"
        second = post_event(client, payload("GROUP_AT_MESSAGE_CREATE", "鲸娘早", "MSG_3",
                                           group_openid="GRP_OPENID_1"))
        assert second.json()["status"] == "duplicate", second.text
        assert len(sends()) == before + 1
        passed += 1
        print("✅ 7 官方通道幂等：同 message_id 只回一次")

        # ========== G. 私聊 ==========
        before = len(sends())
        r = post_event(client, payload("C2C_MESSAGE_CREATE", "在干嘛", "MSG_4"))
        assert r.json()["status"] == "accepted", r.text
        out = sends()[-1]
        assert out["path"] == "/v2/users/USR_OPENID_1/messages", out["path"]
        assert len(sends()) == before + 1
        passed += 1
        print("✅ 8 私聊走 /v2/users/{openid}/messages")

        # ========== H. token 缓存（上面 4 次发送只换 1 次 token） ==========
        with LOCK:
            token_calls = len(TOKEN_CALLS)
        assert token_calls == 1, token_calls
        passed += 1
        print("✅ 9 access_token 缓存复用：多次发送只换一次 token")

        # ========== I. 未知事件类型 → 忽略 ==========
        r = post_event(client, payload("GROUP_ADD_ROBOT", "", "EVT_1", group_openid="GRP_OPENID_1"))
        assert r.json()["status"] == "ignored", r.text
        passed += 1
        print("✅ 10 非消息事件（入群等）安静忽略")

        # ========== J. 频道事件不处理（暂不支持，不报错） ==========
        r = post_event(client, payload("AT_MESSAGE_CREATE", "hi", "EVT_2", channel_id="CH_1"))
        assert r.json()["status"] == "ignored"
        passed += 1
        print("✅ 11 频道(guild)事件忽略，不崩")

    # ========== K. 幂等命名空间：两条通道同一个 message_id 互不影响 ==========
    both = replace(main.cfg, dedup_db=TMP / "seen_ns.db")
    with TestClient(main.create_app(both)) as client:
        nap = client.post("/napcat", json={
            "post_type": "message", "message_type": "private", "self_id": 1000000001,
            "message_id": "SAME_ID", "user_id": 1000000002,
            "message": [{"type": "text", "data": {"text": "你好"}}],
        })
        assert nap.json()["status"] == "accepted", nap.text
        off = post_event(client, payload("C2C_MESSAGE_CREATE", "你好", "SAME_ID"))
        assert off.json()["status"] == "accepted", off.text
        passed += 1
        print("✅ 12 幂等命名空间隔离：同一 message_id 在两条通道互不干扰")

    # ========== L. provider 开关 ==========
    only_official = replace(main.cfg, provider="official", dedup_db=TMP / "seen_p1.db")
    with TestClient(main.create_app(only_official)) as client:
        assert client.post("/napcat", json={"post_type": "message"}).status_code == 404
        assert client.get("/healthz").json()["provider"] == "official"
        passed += 1
        print("✅ 13 BOT_PROVIDER=official 时 /napcat 返回 404")

        only_napcat = replace(main.cfg, provider="napcat", dedup_db=TMP / "seen_p2.db")
    with TestClient(main.create_app(only_napcat)) as client:
        resp = client.post("/official", json={"op": 13, "d": {}})
        assert resp.status_code == 404
        passed += 1
        print("✅ 14 BOT_PROVIDER=napcat 时 /official 返回 404")

    print(f"\n{passed}/14 全部通过 ✅")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(run())
    finally:
        SERVER.shutdown()
        SERVER.server_close()
