# -*- coding: utf-8 -*-
"""设置接口的自动化测试：用临时 .env，绝不碰主人真实的配置。"""

import os
import tempfile
from pathlib import Path

os.environ["PET_SKIP_DOTENV"] = "1"

from fastapi import FastAPI                      # noqa: E402
from fastapi.testclient import TestClient        # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="pet-settings-"))
ENV = TMP / ".env"
ENV.write_text(
    "# 测试用 .env\n"
    "LLM_API_KEY=sk-0123456789abcdefghijklmn\n"
    "LLM_BASE_URL=https://api.deepseek.com/v1\n"
    "LLM_MODEL=deepseek-chat\n"
    "PET_PORT=8080\n",
    encoding="utf-8",
)

os.environ["PET_ENV_FILE"] = str(ENV)

import settings_api                               # noqa: E402

app = FastAPI()
app.include_router(settings_api.router)
client = TestClient(app)

ok = 0
fail = 0


def check(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print("✅", name)
    else:
        fail += 1
        print("❌", name, extra)


# 1. 读取
r = client.get("/api/settings")
data = r.json()
check("1 GET 返回 200", r.status_code == 200, r.status_code)
check("1 不返回明文 Key", "sk-0123456789abcdefghijklmn" not in r.text, r.text[:120])
check("1 返回掩码", data["llm"]["key_mask"].endswith("***") or "***" in data["llm"]["key_mask"], data["llm"]["key_mask"])
check("1 识别到 deepseek", data["llm"]["provider"] == "deepseek", data["llm"]["provider"])
check("1 模型列表非空", len(data["models"]) >= 1, data["models"])
check("1 人设含默认文本", len(data["persona"]["default_text"]) > 20)

# 2. 云端 Key 校验
r = client.post("/api/settings/llm", json={"provider": "zhipu", "api_key": "short", "base_url": "", "model": ""})
check("2 太短的 Key 被拒", r.status_code == 400, r.status_code)
check("2 错误信息带 api_key", "api_key" in r.json()["detail"]["errors"], r.text[:160])

# 3. 明文 http 的云端被拒
r = client.post("/api/settings/llm", json={"provider": "zhipu", "api_key": "0123456789abcdefghijklmn",
                                          "base_url": "http://open.bigmodel.cn/api/paas/v4", "model": "glm-4-flash"})
check("3 云端 http 被拒", r.status_code == 400 and "https" in r.text, r.text[:160])

# 4. 合法保存（切到 ollama，不需要 Key）
r = client.post("/api/settings/llm", json={"provider": "ollama", "base_url": "http://127.0.0.1:11434/v1",
                                          "model": "qwen2.5:7b"})
check("4 保存 ollama 成功", r.status_code == 200, r.text[:200])
env_text = ENV.read_text(encoding="utf-8")
check("4 .env 写了 provider", "LLM_PROVIDER=ollama" in env_text, env_text)
check("4 .env 写了 base_url", "LLM_BASE_URL=http://127.0.0.1:11434/v1" in env_text)
check("4 .env 写了 model", "LLM_MODEL=qwen2.5:7b" in env_text)
check("4 其它行还在", "PET_PORT=8080" in env_text and "# 测试用" in env_text, env_text)

# 5. 保存后状态跟着变
info = client.get("/api/settings").json()["llm"]
check("5 provider=ollama", info["provider"] == "ollama", info["provider"])
check("5 local=true", info["local"] is True, info)

# 6. 模型名非法
r = client.post("/api/settings/llm", json={"provider": "ollama", "base_url": "http://127.0.0.1:11434/v1",
                                          "model": "bad model!!"})
check("6 非法模型名被拒", r.status_code == 400 and "model" in r.json()["detail"]["errors"], r.text[:160])

# 7. base_url 非法
r = client.post("/api/settings/llm", json={"provider": "ollama", "base_url": "127.0.0.1:11434", "model": "qwen2.5:7b"})
check("7 缺协议的 URL 被拒", r.status_code == 400 and "base_url" in r.json()["detail"]["errors"], r.text[:160])

# 8. 人设保存 + 备份 + 恢复默认
persona = settings_api.PERSONA_FILE
old_exists = persona.is_file()
old_text = persona.read_text(encoding="utf-8") if old_exists else ""
try:
    r = client.post("/api/settings/persona", json={"text": "你叫测试娃，口头禅是「喵」，说话不超过十个字。"})
    check("8 保存人设成功", r.status_code == 200, r.text[:160])
    check("8 文件写进去了", persona.is_file() and "测试娃" in persona.read_text(encoding="utf-8"))

    r = client.post("/api/settings/persona", json={"text": "太短"})
    check("8 太短的人设被拒", r.status_code == 400, r.status_code)

    r = client.post("/api/settings/persona/reset")
    body = r.json()
    check("8 恢复默认成功", r.status_code == 200 and not persona.is_file(), r.text[:160])
    check("8 恢复前有备份", bool(body.get("backup")) and Path(body["backup"]).is_file(), body.get("backup"))
    if body.get("backup"):
        Path(body["backup"]).unlink()
finally:
    if old_exists:
        persona.write_text(old_text, encoding="utf-8")
    elif persona.is_file():
        persona.unlink()

# 9. 未知 provider
r = client.post("/api/settings/llm", json={"provider": "openai", "base_url": "", "model": ""})
check("9 未知 provider 被拒", r.status_code == 400, r.status_code)


# 10. 档位表：三档 + 满血双选 + 自定义
tiers = settings_api.OLLAMA_TIERS
ids = [t["id"] for t in tiers]
check("10 档位包含标准/进阶/满血/自定义",
      {"standard", "advanced", "full", "llama70", "custom"}.issubset(set(ids)), ids)
check("10 标准档是 qwen2.5:7b",
      [t for t in tiers if t["id"] == "standard"][0]["model"] == "qwen2.5:7b")
check("10 自定义档没有固定模型名",
      [t for t in tiers if t["id"] == "custom"][0]["model"] == "")

# 11. 切到 ollama 后，GET 里带 tiers（前端据此画下拉）
r = client.post("/api/settings/llm", json={
    "provider": "ollama", "base_url": "http://127.0.0.1:11434/v1",
    "model": "qwen2.5:14b", "api_key": ""})
body = r.json()
check("11 本地档位随状态返回", r.status_code == 200 and len(body["llm"].get("tiers") or []) == 5,
      r.text[:160])
check("11 保存后 model=qwen2.5:14b", body["llm"]["model"] == "qwen2.5:14b", body["llm"].get("model"))

# 12. 一键检测：坏 URL 不崩、给出可读原因
r = client.post("/api/settings/ollama/probe", json={"base_url": "127.0.0.1:11434"})
body = r.json()
check("12 坏 URL 也返回 200", r.status_code == 200, r.status_code)
check("12 坏 URL 判为 bad_url", body.get("reason") == "bad_url", body.get("reason"))
check("12 坏 URL 带提示语", bool(body.get("detail")), body.get("detail"))

# 13. 一键检测：没人监听的端口 → not_running
r = client.post("/api/settings/ollama/probe", json={"base_url": "http://127.0.0.1:59999/v1"})
body = r.json()
check("13 空端口判为 not_running", body.get("reason") == "not_running" and not body.get("ok"),
      body.get("reason"))
check("13 也带 tiers 给前端复用", len(body.get("tiers") or []) == 5)

print("\n%d/%d 通过 %s" % (ok, ok + fail, "✅" if fail == 0 else "❌"))
raise SystemExit(0 if fail == 0 else 1)
