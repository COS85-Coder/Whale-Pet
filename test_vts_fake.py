"""test_vts_fake.py — 用一个假 VTS 服务器验证 vts_controller 的协议逻辑。

为什么需要它：真 VTS 需要人工点 "Allow"、要装模型、要建热键，
不适合当自动化测试。这里按 VTS 官方文档的消息格式实现最小服务端，
让整条链路（握手→鉴权→列热键→触发热键→token 复用→缺热键跳过）跑一遍。

只监听 127.0.0.1 的临时端口，不访问任何外部网络。

    python test_vts_fake.py
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path
from socketserver import StreamRequestHandler, ThreadingTCPServer

sys.path.insert(0, str(Path(__file__).parent))

from vts_controller import VTSController, VTSUnavailable, VTSError  # noqa: E402

from compat import ensure_utf8_console

ensure_utf8_console()


WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

HOTKEYS = [
    {"name": "Emotion_Happy", "hotkeyID": "id-happy", "type": "TriggerAnimation", "description": "开心"},
    {"name": "Emotion_Angry", "hotkeyID": "id-angry", "type": "TriggerAnimation", "description": "生气"},
    {"name": "Action_Nod", "hotkeyID": "id-nod", "type": "TriggerAnimation", "description": "点头"},
    {"name": "Action_ShakeHead", "hotkeyID": "id-shake", "type": "TriggerAnimation", "description": "摇头"},
]
VALID_TOKEN = "fake-token-123456"

STATE = {"token_requests": 0, "auth_ok": 0, "triggered": [], "list_requests": 0,
         "drop_next_trigger": False}
LOCK = threading.Lock()


def fake_reply(payload: dict) -> dict:
    """按 VTS 的规则应答。返回 None 表示不回。"""
    kind = payload.get("messageType") or ""
    data = payload.get("data") or {}

    # VTS 要求每个请求都带 apiName/apiVersion
    if payload.get("apiName") != "VTubeStudioPublicAPI":
        return {"messageType": "APIError", "data": {"errorID": 100, "message": "apiName missing"}}

    if kind == "APIStateRequest":
        return {"messageType": "APIStateResponse",
                "data": {"active": True, "vTubeStudioVersion": "1.30.0",
                         "currentSessionAuthenticated": True}}

    if kind == "AuthenticationTokenRequest":
        if not (3 <= len(data.get("pluginName", "")) <= 32):
            return {"messageType": "APIError", "data": {"errorID": 101, "message": "pluginName bad"}}
        with LOCK:
            STATE["token_requests"] += 1
        return {"messageType": "AuthenticationTokenResponse",
                "data": {"authenticationToken": VALID_TOKEN}}

    if kind == "AuthenticationRequest":
        good = (
            data.get("authenticationToken") == VALID_TOKEN
            and data.get("pluginName") == "DeepSeekHarnessPet"
        )
        if good:
            with LOCK:
                STATE["auth_ok"] += 1
            return {"messageType": "AuthenticationResponse",
                    "data": {"authenticated": True, "reason": "Token valid."}}
        return {"messageType": "AuthenticationResponse",
                "data": {"authenticated": False, "reason": "Token not valid."}}

    if kind == "HotkeysInCurrentModelRequest":
        with LOCK:
            STATE["list_requests"] += 1
        return {"messageType": "HotkeysInCurrentModelResponse",
                "data": {"modelLoaded": True, "modelName": "鲸娘测试模型",
                         "modelID": "model-1", "availableHotkeys": HOTKEYS}}

    if kind == "HotkeyTriggerRequest":
        wanted = data.get("hotkeyID", "")
        hit = next((h for h in HOTKEYS if h["hotkeyID"] == wanted or h["name"] == wanted), None)
        if hit is None:
            return {"messageType": "APIError",
                    "data": {"errorID": 500, "message": f"Hotkey not found: {wanted}"}}
        with LOCK:
            STATE["triggered"].append(hit["name"])
        return {"messageType": "HotkeyTriggerResponse", "data": {"hotkeyID": hit["hotkeyID"]}}

    return {"messageType": "APIError", "data": {"errorID": 999, "message": f"unknown: {kind}"}}


def read_exact(f, n: int) -> bytes:
    buf = f.read(n)
    if len(buf) != n:
        raise ConnectionError("连接提前断开")
    return buf


class Handler(StreamRequestHandler):
    """极简 WebSocket 服务端：只处理文本帧，够测了。"""

    def handle(self) -> None:
        r, w = self.rfile, self.wfile
        # --- HTTP 升级握手 ---
        header = b""
        while not header.endswith(b"\r\n\r\n"):
            chunk = r.read(1)
            if not chunk:
                return
            header += chunk
        key = ""
        for line in header.decode("latin-1").split("\r\n"):
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        w.write(
            ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
             "Connection: Upgrade\r\n"
             f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode()
        )
        w.flush()

        # --- 帧循环 ---
        while True:
            try:
                b1, b2 = read_exact(r, 2)
            except (ConnectionError, OSError):
                return
            opcode = b1 & 0x0F
            masked = b2 & 0x80
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack(">H", read_exact(r, 2))[0]
            elif length == 127:
                length = struct.unpack(">Q", read_exact(r, 8))[0]
            mask = read_exact(r, 4) if masked else b"\x00\x00\x00\x00"
            payload = bytearray(read_exact(r, length))
            if masked:
                for i in range(len(payload)):
                    payload[i] ^= mask[i % 4]

            if opcode == 0x8:  # close
                return
            if opcode == 0x9:  # ping
                self._send_frame(w, 0xA, payload)
                continue
            if opcode != 0x1:
                continue

            try:
                request = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            # 模拟"动作执行到一半 VTS 崩了/断线"：直接掐掉连接，不回包
            if request.get("messageType") == "HotkeyTriggerRequest" and STATE.pop("drop_next_trigger", False):
                return
            reply = fake_reply(request)
            if reply is None:
                continue
            reply["apiName"] = "VTubeStudioPublicAPI"
            reply["apiVersion"] = "1.0"
            reply["requestID"] = request.get("requestID", "")
            self._send_frame(w, 0x1, json.dumps(reply, ensure_ascii=False).encode("utf-8"))

    @staticmethod
    def _send_frame(w, opcode: int, data: bytes) -> None:
        header = bytearray([0x80 | opcode])
        n = len(data)
        if n < 126:
            header.append(n)
        elif n < 65536:
            header.append(126)
            header += struct.pack(">H", n)
        else:
            header.append(127)
            header += struct.pack(">Q", n)
        w.write(bytes(header) + data)
        w.flush()


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def main() -> int:
    ThreadingTCPServer.allow_reuse_address = True
    port = free_port()
    server = ThreadingTCPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()

    token_path = Path(tempfile.gettempdir()) / f"vts_fake_token_{os.getpid()}.json"
    token_path.unlink(missing_ok=True)
    url = f"ws://127.0.0.1:{port}"
    print(f"假 VTS 已启动：{url}")

    ok = 0
    try:
        # 1) 首次连接：应该走 token 申请 + 认证，并落 token 文件
        with VTSController(url=url, token_file=token_path) as ctrl:
            assert ctrl.authenticated
            assert STATE["token_requests"] == 1, STATE
            ok += 1
            print("✅ 1 首次连接：申请 token → 认证通过")

            hotkeys = ctrl.list_hotkeys()
            assert len(hotkeys) == 4 and ctrl.model_name == "鲸娘测试模型", (hotkeys, ctrl.model_name)
            ok += 1
            print("✅ 2 热键列表：4 个 + 模型名正确")

            resp = ctrl.trigger_hotkey("id-happy")
            assert resp["hotkeyID"] == "id-happy"
            ok += 1
            print("✅ 3 trigger_hotkey 按 ID 触发成功")

            out = ctrl.execute_action("happy", "nod")
            assert len(out["triggered"]) == 2, out
            assert not out["failed"], out
            ok += 1
            print("✅ 4 execute_action(happy, nod) 触发 2 个热键")

            out = ctrl.execute_action("shy", "none")  # VTS 里没有 Emotion_Shy
            assert not out["triggered"] and len(out["skipped"]) == 1, out
            ok += 1
            print("✅ 5 缺热键时跳过而不报错（action=none 不算缺）")

            try:
                ctrl.execute_action("shy", strict=True)
            except VTSError:
                ok += 1
                print("✅ 6 strict=True 时才抛 VTSError")
            else:
                raise AssertionError("strict 应该抛异常")

            # 中文别名 + 名字大小写不敏感
            out = ctrl.execute_action("生气", "摇头")
            assert [i["hotkey"] for i in out["triggered"]] == ["Emotion_Angry", "Action_ShakeHead"], out
            ok += 1
            print("✅ 7 中文别名（生气/摇头）映射正确")

        # 2) 二次连接：复用 token 文件，不该再弹窗申请；顺便测断线重连
        with VTSController(url=url, token_file=token_path) as ctrl:
            assert ctrl.authenticated
            hotkeys = ctrl.list_hotkeys()
            STATE["drop_next_trigger"] = True  # 下一次触发时服务端直接掐线
            out = ctrl.execute_action("happy", available=hotkeys)
            assert len(out["triggered"]) == 1, out
            assert not out["failed"], out
        assert STATE["token_requests"] == 1, STATE
        ok += 1
        print("✅ 8 token 复用 + 断线自动重连一次后成功触发")

        # 3) VTS 没开：必须快速失败、不卡住
        dead_port = free_port()
        t0 = time.monotonic()
        try:
            VTSController(url=f"ws://127.0.0.1:{dead_port}", token_file=token_path).connect()
        except VTSUnavailable:
            elapsed = time.monotonic() - t0
            assert elapsed < 3.0, elapsed
            ok += 1
            print(f"✅ 9 VTS 未启动时优雅失败（{elapsed:.2f}s 内抛 VTSUnavailable）")
        else:
            raise AssertionError("应该抛 VTSUnavailable")

        print(f"\n触发记录：{STATE['triggered']}")
        print(f"{ok}/9 全部通过 ✅")
        return 0
    finally:
        server.shutdown()
        server.server_close()
        token_path.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
