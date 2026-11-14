"""test_main_flow.py — 不用真 QQ、不用真模型，验证第四步的桥接逻辑。

做法：
  · 起一个假的 NapCat HTTP API（只收 send_group_msg / send_private_msg）
  · 用 FastAPI 的 TestClient 往 /napcat 灌 OneBot 事件
  · LLM 走 mock 模式（不设 Key），VTS 指到一个死端口

覆盖：自己消息过滤、群聊 @ 触发、幂等去重、限流、纯图片跳过、
      模型抛异常时的兜底回复、VTS 挂掉仍能回话、webhook 口令校验。

    python test_main_flow.py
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

SELF_ID = "1000000001"
GROUP_ID = 987654321
FRIEND_ID = 1000000002

# ---- 关键：必须在 import main 之前把环境变量摆好（main 在 import 时读配置）----
TMP = Path(tempfile.mkdtemp(prefix="pet_main_test_"))
DEAD_PORT = 65533  # 本地几乎不可能被占用
os.environ.update({
    "PET_SKIP_DOTENV": "1",            # 不读本机 .env：测试结果跟跑在哪台机器无关
    "LLM_API_KEY": "",                 # 强制 mock
    "PET_SELF_ID": SELF_ID,
    "PET_NAMES": "鲸娘,鲸鲸",
    "PET_GROUP_MODE": "mention",
    "PET_ALLOWED_GROUPS": "",
    "PET_ALLOWED_PRIVATE": "",
    "PET_MIN_INTERVAL": "0",
    "PET_MAX_PER_MINUTE": "50",
    "PET_IDEMPOTENCY_TTL": "300",
    "PET_STATE_DB": str(TMP / "state.db"),
    "PET_DEDUP_DB": str(TMP / "seen.db"),
    "PET_VTS_ENABLED": "0",
    "VTS_URL": f"ws://127.0.0.1:{DEAD_PORT}",
    "NAPCAT_WEBHOOK_SECRET": "",
    "NAPCAT_TOKEN": "fake-token",
})

import main  # noqa: E402
import llm_client  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

SENT: list[dict] = []
LOCK = threading.Lock()


class FakeNapCat(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            body = {"raw": raw.decode("utf-8", "replace")}
        with LOCK:
            SENT.append({"path": self.path, "body": body,
                         "auth": self.headers.get("Authorization", "")})
        resp = json.dumps({"status": "ok", "retcode": 0, "data": {"message_id": 90000 + len(SENT)}})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp.encode())))
        self.end_headers()
        self.wfile.write(resp.encode())

    def log_message(self, *args) -> None:  # 别刷屏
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
    raise RuntimeError("假 NapCat 没起来")


def group_event(mid: int, text: str = "你好", at: bool = True, uid: int = FRIEND_ID) -> dict:
    message = []
    if at:
        message.append({"type": "at", "data": {"qq": SELF_ID}})
    message.append({"type": "text", "data": {"text": text}})
    return {
        "post_type": "message", "message_type": "group", "sub_type": "normal",
        "self_id": int(SELF_ID), "message_id": mid, "group_id": GROUP_ID,
        "user_id": uid, "message": message,
        "sender": {"user_id": uid, "nickname": "豆"}, "time": int(time.time()),
    }


def private_event(mid: int, text: str = "你好", uid: int = FRIEND_ID) -> dict:
    return {
        "post_type": "message", "message_type": "private", "sub_type": "friend",
        "self_id": int(SELF_ID), "message_id": mid, "user_id": uid,
        "message": [{"type": "text", "data": {"text": text}}],
        "sender": {"user_id": uid, "nickname": "豆"}, "time": int(time.time()),
    }


def count_sends() -> int:
    with LOCK:
        return len(SENT)


def last_text() -> str:
    with LOCK:
        return SENT[-1]["body"]["message"][0]["data"]["text"]


def main_test() -> int:
    port = free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), FakeNapCat)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    wait_server(port)

    main.cfg.napcat_api = f"http://127.0.0.1:{port}"
    passed = 0
    try:
        with TestClient(main.app) as client:
            # 1) 自己发的消息 → 丢掉（死循环入口）
            ev = private_event(1)
            ev["user_id"] = int(SELF_ID)
            assert client.post("/napcat", json=ev).json()["status"] == "ignored"
            assert count_sends() == 0
            passed += 1
            print("✅ 1 自己发的消息被过滤，不会自己回自己")

            # 2) 非 message 事件 → 丢掉
            assert client.post("/napcat", json={"post_type": "notice", "notice_type": "x"}).json()["status"] == "ignored"
            assert count_sends() == 0
            passed += 1
            print("✅ 2 notice / meta_event 被忽略")

            # 3) 群里没 @ 也没叫名字 → 不出声
            r = client.post("/napcat", json=group_event(2, "今天天气不错", at=False)).json()
            assert r["status"] == "ignored", r
            assert count_sends() == 0
            passed += 1
            print("✅ 3 群聊没被叫到时不插嘴（mention 模式）")

            # 4) @ 了 → 回一条，且用的是 message 数组（不会 CQ 码转义出事）
            r = client.post("/napcat", json=group_event(3, "你好")).json()
            assert r["status"] == "accepted", r
            assert count_sends() == 1
            with LOCK:
                sent = SENT[-1]
            assert sent["path"].endswith("/send_group_msg"), sent
            assert sent["body"]["group_id"] == GROUP_ID
            assert sent["body"]["message"][0]["type"] == "text"
            assert sent["auth"] == "Bearer fake-token"
            assert last_text().strip()
            passed += 1
            print(f"✅ 4 @ 触发并回复：{last_text()!r}")

            # 5) 同一条 message_id 重推 → duplicate，不再发第二遍
            r = client.post("/napcat", json=group_event(3, "你好")).json()
            assert r["status"] == "duplicate", r
            assert count_sends() == 1
            passed += 1
            print("✅ 5 幂等：同 message_id 重推只回一次")

            # 6) 私聊直接回
            r = client.post("/napcat", json=private_event(4, "在吗")).json()
            assert r["status"] == "accepted"
            with LOCK:
                assert SENT[-1]["path"].endswith("/send_private_msg")
                assert SENT[-1]["body"]["user_id"] == FRIEND_ID
            passed += 1
            print("✅ 6 私聊回复走 send_private_msg")

            # 7) 纯图片消息（没有 text 段）→ 安静跳过
            img = private_event(5)
            img["message"] = [{"type": "image", "data": {"file": "a.jpg"}}]
            assert client.post("/napcat", json=img).json()["status"] == "ignored"
            passed += 1
            print("✅ 7 纯图片消息跳过（不瞎回）")

            # 8) 群里叫名字不 @ 也能触发
            r = client.post("/napcat", json=group_event(6, "鲸娘在干嘛", at=False)).json()
            assert r["status"] == "accepted", r
            passed += 1
            print("✅ 8 叫名字也能唤醒")

            # 9) healthz
            health = client.get("/healthz").json()
            assert health["ok"] and health["llm"] == "mock" and health["seenKeys"] >= 3, health
            passed += 1
            print(f"✅ 9 /healthz 正常：seenKeys={health['seenKeys']}")

        # 10) 模型抛异常 → 仍要发出一句兜底文字，不能沉默
        original = llm_client.reply_to_message
        llm_client.reply_to_message = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("模型炸了"))
        try:
            with TestClient(main.app) as client:
                before = count_sends()
                r = client.post("/napcat", json=private_event(7, "喂")).json()
                assert r["status"] == "accepted", r
                assert count_sends() == before + 1
                assert "头晕" in last_text(), last_text()
                passed += 1
                print(f"✅ 10 模型炸了仍发兜底：{last_text()!r}")
        finally:
            llm_client.reply_to_message = original

        # 11) VTS 挂掉（死端口）→ 照样回复，只是没有动作
        with TestClient(main.create_app(replace(main.cfg, vts_enabled=True))) as client:
            before = count_sends()
            r = client.post("/napcat", json=private_event(8, "抱抱")).json()
            assert r["status"] == "accepted", r
            assert count_sends() == before + 1
            passed += 1
            print("✅ 11 VTS 连不上时只降级、不吞消息")

        # 12) webhook 口令校验
        secured = main.create_app(replace(main.cfg, webhook_secret="s3cret",
                                          dedup_db=TMP / "seen_secure.db"))
        with TestClient(secured) as client:
            assert client.post("/napcat", json=private_event(9, "hi")).status_code == 401
            ok = client.post("/napcat", json=private_event(10, "hi"),
                             headers={"Authorization": "Bearer s3cret"})
            assert ok.status_code == 200 and ok.json()["status"] == "accepted"
            passed += 1
            print("✅ 12 webhook 口令：错的 401，对的放行")

        # 13) 限流：每分钟 2 条，连发 4 条只回 2 条
        limited = main.create_app(replace(main.cfg, min_interval=0.0, max_per_minute=2,
                                          group_mode="all",
                                          dedup_db=TMP / "seen_rate.db"))
        with TestClient(limited) as client:
            before = count_sends()
            statuses = [client.post("/napcat", json=private_event(20 + i, "在吗")).json()["status"]
                        for i in range(4)]
            assert statuses.count("accepted") == 2, statuses
            assert statuses.count("rate_limited") == 2, statuses
            assert count_sends() == before + 2
            passed += 1
            print(f"✅ 13 限流生效：{statuses}")

        print(f"\n{passed}/13 全部通过 ✅")
        return 0
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    sys.exit(main_test())
