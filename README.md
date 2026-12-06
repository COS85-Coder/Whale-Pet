# QQ Live2D Pet · 鲸娘

> **Live2D 模型素材版权：**由 B站 UP主【六青】、【神宫凉子】等联合创作，遵循 **CC BY-NC-SA 4.0** 协议开源。
> 禁止商业售卖，感谢画师太太们的用爱发电！二次分发请保留署名与协议。


> **<span style="color:#d0021b">⚠️ 开源仓库只包含桌宠外壳框架：`static/models/` 已被 `.gitignore` 屏蔽，仓库里没有任何 Live2D 模型。内测安装包按画师授权（CC BY-NC-SA 4.0）附带模型，仅限个人使用、禁止商用。</span>**

> **<span style="color:#d0021b">🔒 `static/models/` 整个目录已被 `.gitignore` 物理屏蔽（含「大鲸鲸」「小鲸鲸」两套私人模型），永远不会被提交到任何公共仓库。</span>**

把一只「有情绪的鲸娘」接到 QQ 上：她记得你对她的好，会饿、会累、会闹小脾气，
心情变化会写在脸上（驱动本地 Live2D 模型做表情和动作），而不是每次回复都像换了个人。

> 一个可以接入 QQ 聊天、具备情绪数值状态机、并能驱动本地 Live2D 模型做出对应动作的桌宠系统。

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)
![Live2D](https://img.shields.io/badge/Live2D-Cubism%204-ff69b4)

> **开发状态**：功能已冻结，36 项离线测试全绿；正在等待真实 NapCat / 官方 Bot / VTS 环境联调。

## 项目亮点

- **真的会变的情绪**：五个连续数值（效价 / 唤醒 / 支配感 / 饥饿 / 好感）存在 SQLite 里，
  按指数曲线随时间衰减——离线四小时回来，她是真的饿，不是装的。
- **说话受数值约束**：心情、饥饿、好感会被拼进 System Prompt，同时模型给的情绪标签
  还要过一道"数值否决"（饿扁了就装不出开心）。
- **本地 Live2D 渲染**：模型和三个前端库都随仓库下发，断网也能出画面；
  情绪 → 表情、动作 → 动作组，喂饭会张嘴。
- **两条 QQ 通道**：本地 NapCat（OneBot 11）+ 腾讯官方 Bot（Ed25519 验签、被动回复），
  `BOT_PROVIDER=both` 可同时开，互不干扰。
- **严格防死循环**：自身消息过滤、白名单、@/叫名字触发、限流、SQLite 原子幂等，
  全部收在一个 Guard 里，任何通道进来的消息都得过这层。
- **跨平台**：Windows / macOS / Linux 都能跑，纯 Python + 一个静态页面，不需要 Node。
- **不硬编码密钥**：Key、AppSecret、群号全走 `.env`，`.env` 在 `.gitignore` 里。

---

## 目录

- [它是什么](#它是什么)
- [项目亮点](#项目亮点)
- [系统架构](#系统架构)
- [目录结构](#目录结构)
- [快速开始](#快速开始)
- [大模型怎么配（智谱 / DeepSeek / 本地 Ollama）](#大模型怎么配智谱--deepseek--本地-ollama)
- [图形化设置面板](#图形化设置面板)
- [本地网页界面](#本地网页界面)
- [桌面版（Electron）](#桌面版electron)
- [配置说明（.env）](#配置说明env)
- [人设：让她变成你想要的样子](#人设让她变成你想要的样子)
- [通道一：NapCat（本地 OneBot）](#通道一napcat本地-onebot)
- [通道二：官方 QQ Bot](#通道二官方-qq-bot)
- [Live2D 换模型教程](#live2d-换模型教程)
- [在 VTube Studio 里建热键](#在-vtube-studio-里建热键)
- [情绪是怎么算的](#情绪是怎么算的)
- [安全与隐私](#安全与隐私)
- [测试](#测试)
- [常见问题](#常见问题)
- [致谢](#致谢)
- [许可证](#许可证)

---

## 它是什么

一句话：**把"数值"翻译成"表现"**。

- 输入：QQ 消息（本地 NapCat 通道，或腾讯官方 Bot 通道）
- 大脑：任意 OpenAI 兼容接口的大模型（默认 DeepSeek）
- 记性：SQLite 里五个连续数值（效价 / 唤醒 / 支配感 / 饥饿 / 好感），随时间指数衰减
- 表现：VTube Studio 的官方 API，用热键触发表情和动作

三层职责分得很开：

| 层 | 负责 | 不负责 |
|---|---|---|
| 数值层 | "她现在什么状态"（随时间变化） | 说什么话 |
| 语言层 | 把状态写成 Prompt，让模型说人话，要求输出 JSON | 记住状态 |
| 表现层 | 情绪标签 → VTS 热键 | 理解语义 |

好处是：模型换了、VTS 关了、QQ 掉线了，其余部分照常工作。

---

## 系统架构

```
                    ┌─────────────────────────────┐
   主人发消息  ────► │  通道适配器                  │
                    │  · NapCat /napcat (OneBot11)│
                    │  · 官方 Bot /official (v2)  │
                    └──────────────┬──────────────┘
                                   │ 统一成 Inbound
                                   ▼
                    ┌─────────────────────────────┐
                    │  Guard：唯一安检口           │
                    │  ① 白名单                    │
                    │  ② 触发条件（@/叫名字）       │
                    │  ③ 限流（间隔 + 每分钟上限）  │
                    │  ④ 幂等占位（SQLite 原子插入）│
                    └──────────────┬──────────────┘
                                   │ 立刻 200（先 ack 再干活）
                                   ▼  后台任务
     ┌──────────────────────────────────────────────────┐
     │ 1. 读状态（读时自动做指数衰减）                     │
     │ 2. 拼 Prompt（人设 + 心情数值 + 输出格式）          │
     │ 3. 调大模型 ──► JSON {reply, emotion, action}     │
     │ 4. 发消息（NapCat HTTP API / 官方 v2 API）         │
     │ 5. 记短记忆（3 轮）→ 更新数值 → 驱动 VTS           │
     └───────────────────────────┬──────────────────────┘
                                 │ emotion / action
                                 ▼
                    ┌─────────────────────────────┐
                    │  VTube Studio（WebSocket）   │
                    │  鉴权 → HotkeyTriggerRequest│
                    └──────────────┬──────────────┘
                                   ▼
                             Live2D 模型动起来
```

关键取舍：

- **两条通道共用同一个 Guard**。字段名各家不同，但"该不该回"的标准必须一样，
  所以判断只写一遍，通道只做翻译。
- **先 ack 再处理**。webhook 里只做校验和占位，几毫秒返回 200；调模型要几秒，
  不能让对方等（等久了会重推，反而制造重复）。
- **数值驱动表现，模型只负责说话**。心情不是让模型"演"出来的，是算出来的。

---

## 目录结构

```
qq-live2d-pet/
├── main.py              # 应用入口：两个 webhook、处理管线、VTS 驱动
├── guard.py             # Inbound 结构 + Guard（白名单/触发/限流/幂等）
├── official_bot.py      # 官方通道：Ed25519 验签、token、发消息、事件解析
├── privacy.py           # 日志脱敏：QQ 号/密钥掩码、聊天内容只留指纹
├── state_manager.py     # 情绪数值状态机（SQLite + 指数衰减）
├── descriptors.py       # 数值 → 中文描述（阈值只有一份）
├── prompt_engine.py     # Prompt 组装、情绪映射、JSON 解析（五层容错）
├── llm_client.py        # OpenAI 兼容接口调用（无 Key 自动 mock）
├── vts_controller.py    # VTube Studio WebSocket 客户端
├── api_bridge.py        # 网页后端：/api/chat、/api/feed、/api/status
├── frontend_routes.py   # 页面路由：/ 与 /pet，并把 static/ 挂到 /static
├── index.html           # 桌宠网页：聊天框 + Live2D 渲染 + 情绪联动
├── compat.py            # Windows 控制台 UTF-8 兜底（避免中文日志崩掉）
├── static/
│   ├── vendor/          # PIXI / Cubism Core / pixi-live2d-display 本地副本
│   └── models/haru/     # haru 模型（moc3 + 贴图 + 表情 + 动作）
├── test_main_flow.py    # NapCat 通道 13 项测试（假 NapCat + TestClient）
├── test_official.py     # 官方通道 14 项测试（假官方 API + 真实 Ed25519）
├── test_vts_fake.py     # VTS 9 项测试（手写假 WebSocket 服务端）
├── electron/            # 桌面版外壳（Electron）
│   ├── main.js          # 主进程：透明置顶窗口 + 自动拉起后端 + 托盘
│   ├── preload.js       # 拖拽（模型画布/拖动胶囊/右键/Alt）+ 关闭键 + 鼠标穿透智能开关
│   ├── package.json     # 依赖与 electron-builder 打包配置
│   └── assets/          # 图标（icon.png / icon.ico）
├── requirements.txt
├── LICENSE              # MIT，Copyright (c) 2026 深海鲸娘
├── .env.example         # 配置模板（复制成 .env 再改）
├── .gitignore           # .env / *.db / 日志 / PERSONA_LOAD.txt / MEMORY_FRAGMENTS.txt 全部屏蔽
└── PERSONA_LOAD.example.txt   # 人设模板（复制成 PERSONA_LOAD.txt 再用）
```

---

## 快速开始

环境：Python 3.10+（开发环境 3.13）。

```bash
git clone <你的仓库地址> qq-live2d-pet
cd qq-live2d-pet

python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
# 国内镜像装不上 PyNaCl 时，加 -i https://pypi.org/simple

copy .env.example .env      # Windows
# cp .env.example .env      # macOS / Linux
```

然后**至少改这三行**：

```ini
PET_SELF_ID=你的机器人QQ号
LLM_API_KEY=你的模型Key
PET_ALLOWED_GROUPS=允许她说话的群号
```

国内直连的话，智谱（BigModel）这套配置开箱能用：

```ini
LLM_API_KEY=你的智谱Key
LLM_BASE_URL=https://open.bigmodel.cn/api/paas/v4/
LLM_MODEL=glm-4-flash          # 2~3 秒/条，推荐日常使用
LLM_MODEL_FALLBACK=glm-4.7-flash   # 主模型拥堵时自动顶上
LLM_THINKING=disabled          # GLM-4.5/4.6/4.7 必设，否则正文为空
LLM_MAX_TOKENS=1024
```

具体怎么申请、怎么选模型，见下一节。

不填 `LLM_API_KEY` 也能跑：`llm_client` 会进 mock 模式，用关键词规则回复，
整条链路（状态 → 回复 → 发消息 → 动作）都能通，适合先验证部署。

启动：

```bash
python main.py
# 或 uvicorn main:app --host 127.0.0.1 --port 8080
```

健康检查：

```bash
curl http://127.0.0.1:8080/healthz
# {"ok":true,"provider":"napcat","selfId":"1239***","groupMode":"mention",
#  "llm":"glm-4-flash","vts":{"connected":false,...},"seenKeys":0}
# llm 显示 "mock" 说明没读到 Key；具体原因看 /api/status 的 llm_hint
```

`llm` 显示 `mock` 说明没读到 Key；显示模型名说明已切真实模型。

浏览器打开 **http://127.0.0.1:8080/**（或 `/pet`）就是桌宠网页。

---

## 大模型怎么配（智谱 / DeepSeek / 本地 Ollama）

只要对方提供 OpenAI 兼容的 `/chat/completions`，填 `LLM_BASE_URL` + `LLM_MODEL` 就能用。
下面两套都验证过。

### 智谱 BigModel（推荐，有免费额度）

1. 打开 <https://open.bigmodel.cn/>，注册并实名。
2. 控制台 → API Keys → 新建，复制那串 `xxxxxxxx.yyyyyyyy` 形式的 Key。
3. `.env` 里：

```ini
LLM_API_KEY=你的Key
LLM_BASE_URL=https://open.bigmodel.cn/api/paas/v4/
LLM_MODEL=glm-4-flash
LLM_MODEL_FALLBACK=glm-4.7-flash
LLM_THINKING=disabled
LLM_MAX_TOKENS=1024
LLM_JSON_MODE=1
LLM_TIMEOUT=45
```

**选模型的三个坑**（我们踩过，写在这里省你时间）：

| 现象 | 原因 | 怎么办 |
|---|---|---|
| 回复全是「……信号有点差」 | 免费额度被限流 `429 code 1305` | 填 `LLM_MODEL_FALLBACK` 让程序自动换模型 |
| 模型返回空文本 | `glm-4.7-flash` 会"先思考再回答"，思考把预算吃光了 | `LLM_THINKING=disabled`，并把 `LLM_MAX_TOKENS` 提到 1024 |
| 回复要等 10 秒 | 思考型模型本身慢 | 日常用 `glm-4-flash`（2~3 秒），要更聪明再换回来 |

### DeepSeek

```ini
LLM_API_KEY=sk-你的Key
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_MODEL=deepseek-chat
LLM_THINKING=auto
LLM_MAX_TOKENS=512
```

DeepSeek 不认 `thinking` 字段（会被忽略，不报错），所以 `auto` 就行。

### 本地 Ollama（免费、离线、不联网）

装好之后**不用记模型名**：设置面板里选「本地 Ollama」，会多出一个「模型档位」下拉。

| 档位 | 模型 | 大概要多少显存 | 适合谁 |
|---|---|---|---|
| 标准版 | `qwen2.5:7b` | 约 6GB | 普通显卡 / 核显，回得最快 |
| 进阶版 | `qwen2.5:14b` | 约 12GB | 中高端显卡，逻辑更稳 |
| 满血版 | `qwen2.5:32b` | 约 24GB | 4090 / 50 系这个级别 |
| 满血版 | `llama3.1:70b` | 约 48GB | 大内存 + CPU 推理，慢但最聪明 |
| 自定义 | 自己填 | — | 例如 `qwen2.5-coder:7b` |

档位只是帮你填模型名，**不会替你下载**。选完点「🔍 一键检测本地环境」，面板会真的去敲
`127.0.0.1:11434`（只读、2 秒超时、不走系统代理、不带任何 Key），然后分三种情况告诉你：

- 没装 / 没启动 → 给一句人话 + 一个「打开 Ollama 官网下载」按钮（Electron 里用系统浏览器打开）；
- 在跑但没这个模型 → 直接给出 `ollama pull qwen2.5:7b`，可以一键复制；
- 在跑且模型已装 → 绿字「已经有 xxx 了，保存后就能用」，顺便列出你已装的模型。


不想花额度、或者想把聊天内容完全留在本机，就用本地开源模型。
接口还是 OpenAI 兼容那一套，只是地址指向本机，**不需要 API Key**。

**1. 装 Ollama**

- Windows / macOS：<https://ollama.com/download> 下载安装，装完 Ollama 会常驻托盘。
- 确认它在跑：浏览器打开 <http://127.0.0.1:11434>，看到 `Ollama is running` 就对了。

**2. 拉一个轻量模型**（命令行，第一次要下载几个 G）

```bat
ollama pull qwen2.5:7b        :: 中文最顺，7B 大约要 5~6G 显存/内存
ollama pull llama3.1:8b       :: 英文更强
ollama pull qwen2.5:3b        :: 显存只有 4G 时用这个，慢一点但能用
```

**3. 改 `.env`**（把云端那三行注释掉）

```ini
LLM_PROVIDER=ollama
LLM_BASE_URL=http://127.0.0.1:11434/v1
LLM_MODEL=qwen2.5:7b
LLM_JSON_MODE=0
LLM_TIMEOUT=120
```

> `LLM_PROVIDER=ollama` 是个快捷方式：填了它，`LLM_BASE_URL` / `LLM_MODEL` 留空就会
> 自动用 `http://127.0.0.1:11434/v1` + `qwen2.5:7b`。**千万不要同时留着云端的
> `LLM_BASE_URL`**，否则它会去连智谱却没有 Key——启动日志里会有黄色告警提醒你。

**4. 重启服务，看启动日志**

```
INFO pet: 本地开源模型模式：qwen2.5:7b @ http://127.0.0.1:11434/v1（不需要 API Key；没起来请先启动 Ollama）
```

**几个实际经验**：

| 现象 | 原因 / 怎么办 |
|---|---|
| 回复是「本鲸娘脑子卡壳了……本地开源模型好像没启动」 | Ollama 没开，或模型名拼错。`ollama list` 看看有没有这个模型 |
| 第一次回复特别慢（10s+） | 模型要加载进显存，之后几条会快很多；显存不够会退回 CPU，更慢 |
| 回复格式不对 / 不是 JSON | 本地小模型不太会守格式，程序会自动重试一次并用规则补情绪；`LLM_JSON_MODE=0` 更稳 |
| 想换更大的模型 | 直接改 `LLM_MODEL=qwen2.5:14b`，重新 `ollama pull` 即可，代码不用动 |

云端和本地可以随时切换：改 `.env` 里那几行 → 保存（15 秒内自动重载）→ 刷新页面。
切回云端就把 `LLM_PROVIDER` 清空、填回 `LLM_API_KEY` + 云端 `LLM_BASE_URL`。

配好之后重启服务，启动日志里会有一行：

```
INFO pet: 大模型运行模式：真实模型调用：glm-4-flash @ https://open.bigmodel.cn/api/paas/v4
```

页面顶部也不会再出现「Mock 兜底模式」的提示条。

---

## 图形化设置面板

不想改 `.env`、也不想记命令？点小窝左上角的 **⚙**（Electron 桌面版同样有，藏在左上角，
因为窗口标题栏是隐藏的），三块设置都在里面：

| 模块 | 能做什么 |
|---|---|
| **大模型与 API** | 下拉切换 智谱 / DeepSeek / 本地 Ollama；选云端才出现 Key 输入框（密码掩码，留空 = 不修改），选本地自动填 `http://127.0.0.1:11434/v1` + `qwen2.5:7b`；右上角那个小标签实时显示「当前：云端（glm-4-flash）」或「当前：本地（qwen2.5:7b）」 |
| **Live2D 模型** | 自动扫描 `static/models/*/` 下所有 `*.model3.json`，选完 **当场热加载**（销毁旧模型 → 载入新的 → 重新挂载），不用刷新；选择记在 localStorage（只是模型路径，不含任何密钥），下次打开还是它 |
| **灵魂与 Prompt** | 直接读写 `PERSONA_LOAD.txt`，保存前自动备份成 `PERSONA_LOAD.txt.bak.<时间戳>`；「恢复默认设定」= 删掉这个文件（程序回落到内置默认人设），删之前同样先备份 |

几个安全设计（不是顺手写的）：

- **Key 不落浏览器**：面板只把 Key `POST /api/settings/llm`，后端写进本机 `.env`；
  读取接口只返回掩码（`0a6a***m69`）和长度，任何页面脚本都拿不到明文。
- **保存即生效**：写完 `.env` 立刻 `env_loader.load_env(reload=True)` + `llm_client.refresh_config()`，
  下一句话就用新配置；「重启后端」只是给桌面版准备的兜底（走 IPC 杀掉再拉起 uvicorn）。
- **防呆**：URL 必须带 `http(s)://` 且云端强制 `https`，模型名只允许字母数字和 `._:/-`，
  Key 至少 16 位；前端不合法就红字 + 按钮变灰，后端还会再验一遍（400 带字段级错误）。
- **不穿透、不缩放**：设置面板在 preload 的「可点区域」白名单里（`.settings-overlay`），
  打开时整块都能点；滚轮护栏把 `.settings-overlay` 加进去了，在面板里怎么滚都不会缩放模型。

接口一览（想自己写脚本调也可以）：

```
GET  /api/settings            当前配置 + 模型列表 + 人设全文
POST /api/settings/llm        { provider, base_url, model, api_key }  → 写 .env
POST /api/settings/persona    { text }                               → 写人设（自动备份）
POST /api/settings/persona/reset                                     → 恢复默认（先备份）
GET  /api/settings/models     只列模型
```

## 本地网页界面

启动服务后打开 `http://127.0.0.1:8080/`：上半屏是 Live2D 模型，下半屏是聊天框。
发一句话 → `/api/chat` → 大模型（或 mock）→ 回复上屏 + 模型换表情/播动作；
点「喂饭」按钮 → 饥饿度下降 + 模型做吃东西的动作。

### 资源全部本地化，不依赖外网

```
static/vendor/          PIXI 6.5.10 / Cubism Core / pixi-live2d-display 0.4.0
static/models/haru/     haru 模型（moc3、贴图、8 个表情、5 个动作）
```

`frontend_routes.py` 把 `static/` 挂到 `/static`，`index.html` 里每类资源都是
「本地副本 → CDN 镜像」的降级链（`SRC_CORE` / `SRC_PIXI` / `SRC_PLUGIN` / `MODELS`）。
**断网也能正常渲染**；只有本地文件被删掉时才会去抓 CDN。

想换模型：把新模型的目录整个放进 `static/models/<名字>/`，然后改 `index.html`
里这两行（搜索 `MODEL_DIR` 就能找到）：

```js
var MODEL_DIR  = "haru";                            // 改成你的目录名
var MODEL_FILE = "haru_greeter_t03.model3.json";    // 改成你的 .model3.json 文件名
```

不想改代码也可以用地址栏临时试：
`http://127.0.0.1:8080/?model=shizuku/shizuku.model3.json`。

新模型目录里必须包含 `.model3.json`，以及它引用的 `.moc3`、贴图、动作、表情文件
（整包一起拷过来最省事）。换完之后如果表情对不上，用控制台的 `__pet.expressions()`
看这个模型真实的表情名，再改 `EMOTION_EXPRESSION`；模型没有表情/动作也不会崩，
只是不会有变化。

### 情绪 → 表情映射（haru）

| 情绪 | 模型表情名 | 文件 | 视觉 |
| --- | --- | --- | --- |
| `happy` | `f04` | F05.exp3.json | 闭眼笑 |
| `excited` | `f05` | F06.exp3.json | 瞪眼挑眉 |
| `shy` | `f06` | F07.exp3.json | 脸红 |
| `neutral` | `f00` | F01.exp3.json | 微张嘴（常态） |
| `sad` | `f07` | F08.exp3.json | 皱眉抿嘴 |
| `angry` | `f02` | F03.exp3.json | 皱眉张嘴 |
| `hungry` | `f00` | F01.exp3.json | 常态（靠文字表达） |
| `sleepy` | `f04` | F05.exp3.json | 闭眼笑 |

> **注意**：haru 的表情文件叫 `F01~F08`，注册进模型的名字却是 `f00~f07`（差一）。
> 代码里写的是**模型里的名字**，直接抄文件名会全部错位一格。

动作方面 haru 只有 `Idle` / `Tap` 两组，所以 `action` 非空时统一播一次 `Tap`，
没有对应动作组也不会报错（`try/catch` 兜住）。

### 侧边栏动作是「程序化」驱动的（whale_DS）

`whale_DS` 这套官方皮**没有可用的动作文件**：`Animation/` 里那几条 `.motion3.json`
动的全是 `ShockR` 这类 VTS 面捕参数，播出来肉眼看不出来；手写新的 `motion3.json`
虽然能被解析成动作组，但 `motionGroups` 里塞进去的是 `null`，`startMotion` 直接返回。

所以四个真动作改成**运行时算缓动、直接写模型参数**（`index.html` 里的 `PROC_TRACKS`）：

| 按钮 | 动作组 | 时长 | 动的参数 | DOM 特效 |
| --- | --- | --- | --- | --- |
| 摸摸头 | `Tap_Nod` | 1.2s | `ParamAngleY` 低头、眼睛眯一下、嘴角上扬 | 粉色 ♥ 上飘 |
| 生气 | `Action_Shake` | 1.3s | `ParamAngleX/Z` 左右甩头、皱眉 | 💢 冒出 |
| 吐泡泡 | `Action_LookAround` | 2.6s | `ParamAngleX` 左右看、`ParamEyeBallX` 眼珠跟 | 气泡上浮 |
| 自拍 | `Action_Jump` | 1.0s | `ParamAngleY/BodyAngleY` 向上弹、眨眼 | ✨ + canvas 蹦一下 |

实现方式（想改动作就改这里）：

```js
// index.html
var PROC_TRACKS = {
  Tap_Nod: { dur: 1.2, tracks: { ParamAngleY: [[0, 0], [0.38, -16], [0.75, -5], [1.2, 0]], ... } }
};
```

每帧在 `afterMotionUpdate` 里把参数写进去（`internalModel.on`），到点自动停、
`mm.groups.idle` 交回 `Idle`。这套写法对任何模型都成立——**模型没有动作文件也能动**。

> 附带产物：`static/models/whale_DS/Animation/{Tap_Nod,Action_Shake,Action_LookAround,Action_Jump}.motion3.json`
> 是同一组动作的 Cubism 标准写法（`_make_motions.py` 生成），留给以后换加载器用；
> 当前前端走的是程序化实现。

### 鼠标追踪 / 呼吸 / 头发尾巴（index.html）

三件事都在同一处：pplyIdleBreath() —— 它挂在 internalModel.on("afterMotionUpdate")，
每帧在 coreModel.update() 之前写参数，所以**我们的值总是最后一句**，
不会被 Idle motion 抢走（这也是为什么不需要 utoUpdateCore = false 那一套手动 update：
pixi-live2d-display 没有这个开关，它等价的东西是 utoUpdate: true + 在 motion 之后写参数）。

| 效果 | 参数 | 幅度 | 说明 |
| --- | --- | --- | --- |
| 呼吸 | ParamBreath | 0 ~ 1，4.2s 一个来回 | 物理和肩部起伏都靠它 |
| 头部追踪 | ParamAngleX / ParamAngleY | ±30° × **30%** | 鼠标位置归一化到 -1~1 |
| 身体追踪 | ParamBodyAngleX / ParamBodyAngleY | ±10° × **70%** | 身体先转、头再跟，比同幅度自然 |
| 眼球 | ParamEyeBallX/Y | ±1（满量程） | 比头更跟手，有"瞄着你"的感觉 |
| 头发/尾巴 | FrontHair*、SideHair*、LateHair*、ShortPonytail* | ±0.1~0.2（范围 ±1） | 见下 |

- **平滑**：TRACK.x += (目标 - x) * (1 - e^(-dt/0.13))，时间常数 130ms，跟帧率无关；
  鼠标离开窗口（mouseleave / lur）目标自动归零，是"慢慢转回来"，不是瞬移。
- **ParamAngleZ 一律不写**：那是物理的活儿，硬写会和 physics3.json 打架（表现为抽搐）。
- **物理不用手动 evaluate**：coreModel.update() 里 Cubism 自己会跑。
- **头发/尾巴为什么是自己动的**：这套 moc 的物理有 131 条设置、299 输入、292 输出，
  但实测粒子不动、输出参数恒 0（它指望 VTS 面捕喂 AngleX/PositionX）。
  与其跟物理较劲，这里按"滞后跟随 + 正弦"直接写那 40 多个头发/尾巴参数，
  幅度很小，只是给一点惯性感。想关掉就把 pplyHairLife(core, t) 那一行注释掉。

### 调试接口

浏览器控制台里可以直接玩：

```js
petPlayEmotion('angry', 'shake_head')   // 手动触发情绪 + 动作
petPlayMotion('Tap_Nod')                // 直接播一个动作（返回 true = 真的播了）
__pet.expressions()                     // 当前模型可用表情名
__pet.motions()                         // 当前模型可用动作组
```

### 页面上的两种提示

- 顶部出现「⚠ Mock 兜底模式：…」→ 没读到 `LLM_API_KEY`，回复是固定台词。
  括号里会写**具体原因**（配置文件不存在 / 文件在但 Key 是空的 / Key 从哪读的）。
  填好 `.env` **保存即可**：页面每 15 秒跟后端对一次状态，会自动变回「真实模型」，
  不用刷新也不用重启。启动日志里也能看到 `API Key 已加载，长度 49（来源：…\.env）`。
- 模型区域出现「模型加载失败：…」→ 会连同**试过的地址**一起列出来：本地
  `static/models` 是否被删、目录名/文件名是否写错、CDN 是否可达，
  或看控制台里 `[live2d]` 开头的报错。
- 回复老是「……信号有点差，等我一下下。」→ 日志里搜 `模型接口 HTTP 429`。免费模型
  （尤其会思考的 `glm-4.7-flash`）高峰期经常拒绝请求，填个 `LLM_MODEL_FALLBACK`
  让 `llm_client` 自动换稳的模型顶上，或把 `LLM_MODEL` 换成 `glm-4-flash`。


---

## 桌面版（Electron）

想把网页变成「桌面上的一只鲸娘」——透明背景、无边框、始终置顶、不占任务栏、
点空白处能穿到桌面——`electron/` 是现成的外壳。

```bash
cd electron
npm install
npm start          # 开发模式
npm run build      # 打包成 Windows .exe（安装版 + 便携版）
```

它会自动探 `127.0.0.1:8080/healthz`：后端已经在跑就直接复用，没跑就自己
`spawn python -m uvicorn main:app`。窗口拖拽、鼠标穿透、托盘菜单、`Ctrl+Alt+Q` 退出
都已经配好；详细说明和踩坑（镜像、透明渲染、`ELECTRON_RUN_AS_NODE`）见
[`electron/README.md`](electron/README.md)。

**拖拽就按在模型身上**：整块模型画布都是拖拽区——按住她的身体直接拖窗口；按钮行里还有一个
常驻的「✥ 拖动」胶囊，按它同样能拖；`Alt + 左键`、右键拖始终可用。**一拖起来她就会难过**（停 Idle → 播难过表情），松手后擦掉、拍拍胸口，约两秒回到待机。
两套皮的表现不一样，都在 index.html 的 CRY_PROFILES 里：

- 小鲸鱼 c_0120：表情「哭」+ 模型自带的泪参数 ParamCheek15（眼泪）/ParamCheek23（泪痕），
  能看到眼眶里含泪、嘴角下垂
- 大鲸鱼 大肥鱼：不流泪（它的泪参数 key2/LCry/RCry 实测无反应），只把眼皮压下来、
  眉毛和嘴角往下做成委屈脸

想换表情或加泪，改 CRY_PROFILES 里对应模型那一段即可。

哭泣由**主进程驱动**，不是页面自己判的：preload 在拖拽真正开始时发 `win:drag-start`，主进程
除了移动窗口，还会 `webContents.send('pet:cry', true)`；松手时发 `pet:cry, false`。这样即使
拖拽中途窗口失焦、系统抢走了 pointer 事件，脸也照样是哭的（早期版本靠 preload 的
`postMessage`，被 blur 打断时"哭一下就没了"）。

**滚轮只在模型身上是缩放**：光标在画布上滚 → 缩放模型（50%~200%，记在 localStorage）；
在侧边栏动作面板、表情面板、状态条、聊天记录上滚 → 只滚面板，模型纹丝不动。实现是
"缩放只在 `#live2d-container` 里触发 + 各面板 `stopPropagation`"双保险。

**布局是固定三段**：模型画布（`flex:1` + `overflow:hidden`）→ 状态面板（三根胶囊条）→
按钮行（喂饭 / 一键变身 / ✥ 拖动 / 粉色小圆点）。画布再小也只在自己框里缩放，
所以模型再大也压不到状态条；「一键变身」换成大鲸鱼时，窗口会自己长高（800 → 940，
夹在屏幕工作区内），换回小鲸鱼再收回去。


---

## 配置说明（.env）

### 通道

| 变量 | 默认 | 说明 |
|---|---|---|
| `BOT_PROVIDER` | `napcat` | `napcat` / `official` / `both`。未启用的通道返回 404 |

### 本服务

| 变量 | 默认 | 说明 |
|---|---|---|
| `PET_HOST` | `127.0.0.1` | 监听地址 |
| `PET_PORT` | `8080` | 监听端口 |
| `PET_SELF_ID` | 空 | 机器人自己的 QQ 号，用来挡掉"自己发的消息" |
| `PET_NAMES` | `鲸娘,鲸鲸` | 群里叫到这些名字就回应（逗号分隔） |
| `PET_GROUP_MODE` | `mention` | `mention`=被 @ 或叫名字才回；`all`=群里每条都回（不推荐） |
| `PET_ALLOWED_GROUPS` | 空 | 群白名单。NapCat 填群号，官方通道填 `group_openid` |
| `PET_ALLOWED_PRIVATE` | 空 | 私聊白名单。NapCat 填 QQ 号，官方填 `openid` |
| `PET_MIN_INTERVAL` | `1.5` | 同一会话两条回复最小间隔（秒） |
| `PET_MAX_PER_MINUTE` | `8` | 同一会话每分钟最多回几条 |
| `PET_IDEMPOTENCY_TTL` | `300` | 幂等键保留秒数（覆盖重推窗口） |
| `PET_FALLBACK_TEXT` | 见示例 | 模型/网络挂了也要发出去的那句话 |
| `PET_STATE_DB` | `pet_state.db` | 情绪数值库 |
| `PET_DEDUP_DB` | `pet_seen.db` | 幂等库 |

### 大模型

| 变量 | 默认 | 说明 |
|---|---|---|
| `LLM_PROVIDER` | 空 | 快捷预设：`ollama`（本地）/ `zhipu` / `deepseek`；填了它，下面两项留空就用预设值 |
| `LLM_API_KEY` | 空 | 留空 = mock 模式（`LLM_PROVIDER=ollama` 时不需要 Key） |
| `LLM_BASE_URL` | `https://api.deepseek.com/v1` | 任何 OpenAI 兼容地址 |
| `LLM_MODEL` | `deepseek-chat` | 模型名 |
| `LLM_MODEL_FALLBACK` | 空 | 主模型彻底失败（常见于免费额度 429）时自动换的替补模型 |
| `LLM_TIMEOUT` | `30` | 单次请求超时（秒） |
| `LLM_JSON_MODE` | `1` | 是否带 `response_format={"type":"json_object"}` |
| `LLM_MAX_TOKENS` | `512` | 输出预算上限（是上限不是花费） |
| `LLM_THINKING` | `auto` | `disabled` = 关掉"先思考再回答"，智谱 GLM-4.5/4.6/4.7 必须设 |
| `LLM_TEMPERATURE` | `0.75` | 语气起伏，0.7~0.8 最有情绪 |

### VTS

| 变量 | 默认 | 说明 |
|---|---|---|
| `PET_VTS_ENABLED` | `1` | `0` = 完全不碰 VTS（纯聊天模式） |
| `VTS_URL` | `ws://127.0.0.1:8001` | VTS 默认 API 端口 |

### NapCat

| 变量 | 默认 | 说明 |
|---|---|---|
| `NAPCAT_API_BASE` | `http://127.0.0.1:3000` | NapCat 的 **HTTP API** 地址 |
| `NAPCAT_TOKEN` | 空 | NapCat 的 access token |
| `NAPCAT_WEBHOOK_SECRET` | 空 | 填了则要求请求带 `Authorization: Bearer <它>` 或 `X-Webhook-Token` |

### 官方 Bot

| 变量 | 说明 |
|---|---|
| `OFFICIAL_APP_ID` | 开放平台的 AppID |
| `OFFICIAL_APP_SECRET` | 开放平台的 AppSecret（**验签密钥，绝不外泄**） |
| `OFFICIAL_API_BASE` | 默认 `https://api.sgroup.qq.com` |
| `OFFICIAL_TOKEN_URL` | 默认 `https://bots.qq.com/app/getAppAccessToken` |

---

## 人设：让她变成你想要的样子

默认人设写在 `prompt_engine.py` 的 `DEFAULT_PERSONA`，开箱就是「鲸娘，傲娇带甜的蓝毛小鲸鱼」。
想换成自己家孩子：

```bash
copy PERSONA_LOAD.example.txt PERSONA_LOAD.txt    # Windows
# cp PERSONA_LOAD.example.txt PERSONA_LOAD.txt    # macOS / Linux
```

然后改 `PERSONA_LOAD.txt`，**存盘即生效**（`build_prompt` 每次请求都重读文件，不用重启）。

### 人设和记忆是两份文件

| 文件 | 装着什么 | 进不进 Prompt |
| --- | --- | --- |
| `PERSONA_LOAD.txt` | 她是谁：称呼、性格、绝对法则、说话方式 | 所有通道（网页/群聊/单聊）**都注入** |
| `MEMORY_FRAGMENTS.txt` | 她记得的事：你的学校、offer、工资、八卦 | **只有私聊注入** |

为什么要拆：记忆里有「主人的专业」「实习 offer 多少钱」这类东西。
塞进群聊的 System Prompt 就等于把隐私递到别人嘴边——她完全可能张口就说出来。
所以代码里 `build_prompt(include_memory=...)` 默认是 `False`：

- 本地网页 `/api/chat` → `True`（只有你自己看）
- QQ 群聊 → `False`
- QQ 单聊 → `True`

记忆文件不存在就什么都不注入，零成本零风险。`MEMORY_FRAGMENTS.txt` 也在 `.gitignore` 里。

几点说明：

- 人设文件整段替换默认人设，所以里面写「对她说的话」，不是「给别人看的说明书」。
- `PERSONA_LOAD.txt` 已在 `.gitignore` 里。人设里常出现真实称呼、作息、生活习惯，
  这类东西不该进仓库——开源仓库只放空模板 `PERSONA_LOAD.example.txt`。
- 别在人设里写数值规则（「饿了就凶」这种），那部分由 `prompt_engine` 负责，
  两套规则打架时模型会左右为难。
- 想微调情绪阈值、事件加成，改 `state_manager.py` 的 `INTERACTIONS`、`TAU`、`BASELINE`
  和 `descriptors.py` 的档位表，都是纯数据。
- 群聊里她要是突然提起你的私事，先查 `MEMORY_FRAGMENTS.txt` 是不是被人手动塞进了人设文件。

---

## 通道一：NapCat（本地 OneBot）

适合：自己电脑上跑、用**小号**、能完全控制。

1. 装 NapCat，登录**小号**（不要用主号，封了会心疼）。
2. 打开「网络配置」→ 新建 **HTTP 服务器**（这是"发消息"的出口，默认 3000）。
3. 再新建 **HTTP 客户端 / Webhook**（这是"收消息"的入口）：
   - 上报地址：`http://127.0.0.1:8080/napcat`
   - 消息格式：`array`（本项目的 `extract_text` 也兼容 CQ 字符串，但 array 更稳）
4. 启动本项目，`BOT_PROVIDER=napcat`。
5. 私聊小号发一句「你好」，看日志里有没有 `已回复 napcat private 12391*** ... mid=...`。
   看到 `mid=` 才是真发出去了。

> 两个端口别搞混：**3000 是 NapCat 的 API**（我去它那儿发消息），
> **8080 是本项目的 webhook**（它往我这儿推消息）。填反了会出现"能收不能发"。

---

## 通道二：官方 QQ Bot

适合：想要合规、长期、不折腾登录态的场景。代价是权限和额度都受平台管。

### 1. 申请

1. 打开 [QQ 机器人开放平台](https://q.qq.com/)，用 QQ 登录。
2. 「应用管理」→ 创建机器人应用，拿到 **AppID** 和 **AppSecret**。
3. 在「开发设置」里配置**回调地址**（见下）。
4. 在「功能配置」里选消息列表：至少勾上 **群聊 @ 消息**、**单聊消息**。
5. 发布/沙箱调试：把自己的 QQ 或测试群加进沙箱，只有沙箱内能收到事件。

### 2. 回调地址的硬性要求

- 必须 **公网可访问的 HTTPS**
- 端口只允许 **80 / 443 / 8080 / 8443**
- 路径填 `https://你的域名/official`

本地开发用内网穿透（frp、cloudflared 等）把 `127.0.0.1:8080` 映射出去即可。
**这不是绕过风控**——是把官方回调安全地转进本机。

### 3. 平台会先验证你的地址

保存回调地址时，平台会 POST 一个 `op=13` 的事件：

```json
{"op": 13, "d": {"plain_token": "Arq0D5A61EgUu4OxUvOp", "event_ts": "1725442341"}}
```

本服务会回：

```json
{"plain_token": "Arq0D5A61EgUu4OxUvOp", "signature": "87befc99..."}
```

其中 `signature = hex(Ed25519_sign(event_ts + plain_token))`，
密钥由 `AppSecret` 自我重复到 32 字节后生成。这一步不做，地址根本保存不了。

### 4. 验签

之后每个事件都会带：

| Header | 内容 |
|---|---|
| `X-Signature-Ed25519` | 签名（hex） |
| `X-Signature-Timestamp` | 时间戳 |

签名体是 `timestamp + 原始 body 字节`。所以路由里必须 `await request.body()`
再解析——**不能**用框架的参数解析（重新序列化后字节变了，验签必挂）。

验证失败一律 401 且不解析内容。

### 5. 发消息：只做被动回复

官方对「主动推送」有条数限制，对「被动回复」不限额。所以本项目一律带上
触发那条消息的 `msg_id`（5 分钟窗口内）：

```
POST https://api.sgroup.qq.com/v2/groups/{group_openid}/messages
Authorization: QQBot <access_token>
{"content": "在的，叫我干嘛。", "msg_type": 0, "msg_id": "<触发消息id>", "msg_seq": 1}
```

这既合规，也符合桌宠的定位：**你不理她，她不打扰你**。

### 6. 注意

- 群里只有 **@ 她** 才会收到事件，所以官方通道天然就是 `mention` 模式。
- 频道（guild）消息目前**不支持**，收到会安静忽略（接口是
  `/channels/{channel_id}/messages`，需要的话可以自己加）。
- `access_token` 有效期约 2 小时，本项目会自动缓存并提前 1 分钟刷新。

---

## Live2D 换模型教程

想换成自己的皮（或别的公皮），三步就行，**不用改任何 Python 代码**。

**1) 把模型放进 `static/models/<名字>/`**

Cubism 4 导出的目录结构原样丢进去即可：

```
static/models/my_pet/
├── my_pet.model3.json      ← 入口文件
├── my_pet.moc3
├── textures/…              （或 texture_00.png 这种平铺）
├── physics3.json / pose3.json
├── expressions/…           （可选）
└── motions/…               （可选）
```

**2) 改 `index.html` 顶部两行**

```js
var MODEL_DIR  = "my_pet";                    // static/models/ 下的目录名
var MODEL_FILE = "my_pet.model3.json";        // 该目录里的入口文件
```

想临时试另一个模型，不改代码也行：地址栏加 `?model=my_pet/my_pet.model3.json`。
加载失败时页面会写明试过哪些地址、该去哪找文件，不会静默变成空白。

**3) 对一下表情名**

表情名每个模型都不一样（这套鲸娘叫「哭」「生气」「爱心眼」，haru 叫 `f00`~`f07`）。
打开 `emotion_mapping.json`，照着模型里的真实名字填：

```json
"models": {
  "my_pet.model3.json": {
    "rest": "默认",
    "emotions": { "happy": "开心兴奋", "angry": "生气", "shy": "脸红", "sad": "悲伤" },
    "actionMotions": { "pat": "Tap_Nod", "bubble": "Action_LookAround" }
  }
}
```

- 填错/留空不会崩，前端会回落到内置表并 `console.warn` 提示。
- 侧边栏的点头/摇头/左右看/跳一下是**程序化动作**（`index.html` 的 `PROC_TRACKS`），
  直接改参数驱动，所以换了模型也照样能用，不依赖模型自带动画。
- 拖拽时的难过脸在 `CRY_PROFILES` 里，按模型文件名分别配（表情 + 泪参数）。

**素材授权**：代码是 MIT，模型不是。haru 是 Live2D 官方示例模型；鲸娘用的是
**官方原版「大鲸鱼」公皮，禁止二次分发** —— 仓库里不放它的 moc3 / 贴图 / 动作文件，
要自己下载放进 `static/models/`。换别的皮请先读作者的那份许可。

---

## 在 VTube Studio 里建热键

VTS 只认热键，所以要把"情绪/动作"和热键对上。在 VTS 里：**设置 → 热键 → 新建热键**，
名字按下面填（大小写不敏感，空格可省），然后在「动作」里绑到模型的参数/表情动画上。

### 情绪热键（`prompt_engine.EMOTION_HOTKEYS`）

| 情绪 | 热键名 | 什么时候会被触发 |
|---|---|---|
| happy | `Emotion_Happy` | 效价 ≥ 25，心情不错 |
| excited | `Emotion_Excited` | 效价高且唤醒高，兴奋 |
| shy | `Emotion_Shy` | 好感高 + 平静时（傲娇专用档） |
| neutral | `Emotion_Neutral` | 其余情况 |
| sad | `Emotion_Sad` | 效价 ≤ -25，不高兴/委屈 |
| angry | `Emotion_Angry` | 效价很低且唤醒高，生气 |
| hungry | `Emotion_Hungry` | 饥饿度 ≥ 88，或者饿了但没气力演别的 |
| sleepy | `Emotion_Sleepy` | 唤醒 ≤ 12，困了 |

### 动作热键（`prompt_engine.ACTION_HOTKEYS`）

| 动作 | 热键名 |
|---|---|
| nod（点头） | `Action_Nod` |
| shake_head（摇头） | `Action_ShakeHead` |
| tilt_head（歪头） | `Action_TiltHead` |
| wave（挥手） | `Action_Wave` |
| clap（鼓掌） | `Action_Clap` |
| cover_face（捂脸） | `Action_CoverFace` |
| look_away（移开视线） | `Action_LookAway` |
| stretch（伸懒腰） | `Action_Stretch` |
| yawn（打哈欠） | `Action_Yawn` |
| eat（吃东西） | `Action_Eat` |

> 这些名字是**占位约定**。你在 VTS 里起别的名字也行，改
> `prompt_engine.py` 里的两个字典即可；找不到的热键会被跳过并记日志，不会崩。

### 第一次连接

启动 VTS → 本服务第一次触发时，VTS 会弹窗「是否允许插件 XX 访问」→ 点**允许**。
之后 token 会存在 `vts_token.json`（已在 `.gitignore` 里），不用每次点。

验证：

```bash
python vts_controller.py --list          # 列出当前模型的所有热键
python vts_controller.py --demo happy nod  # 试一下
```

---

## 情绪是怎么算的

### 双轨制

- **连续轨道**：五个数值存在 SQLite，随时间指数衰减 → 决定"她现在什么样"
- **离散轨道**：大模型输出一个情绪标签 → 决定"VTS 播哪个热键"

VTS 只认离散热键，模型只会说话，所以两层都要有。

### 五个数值

| 数值 | 范围 | 基线 | 半衰期 | 含义 |
|---|---|---|---|---|
| valence（效价） | **-100 ~ 100** | 0 | 30 分钟 | 负数=生气/委屈/吃醋，正数=开心 |
| arousal（唤醒） | 0 ~ 100 | 0 | 15 分钟 | 精神度，低=困 |
| dominance（支配感） | 0 ~ 100 | 0 | 40 分钟 | 底气，低=怂 |
| hunger（饥饿） | 0 ~ 100 | 100 | 4 小时 | 越放越饿 |
| affection（好感） | 0 ~ 100 | 50 | 3 天 | 双向回落，50 是中性线 |

### 为什么用指数衰减而不是线性

线性衰减（每分钟 -1）的问题：结果和你多久调用一次有关，离线一整晚就直接越界。
指数衰减 `value' = baseline + (value-baseline)·e^(-Δt/τ)` 与调用频率无关，
且永远贴着基线不会越界。

### 事件表（纯数据）

| 互动 | 变化 |
|---|---|
| 聊天 chat | 好感 +1.5，效价 +2，唤醒 +1 |
| 夸奖 praise | 好感 +3，效价 +8，支配 +2 |
| 挨骂 scold | 好感 -2.5，效价 -8，支配 -4，唤醒 +6 |
| 喂食 feed | 饥饿 -25，好感 +3，效价 +6 |
| 玩耍 play | 效价 +10，唤醒 +12，好感 +2 |
| 冷落 ignore | 好感 -1，效价 -2 |

顺序很重要：**先衰减再叠加增量**。否则"离线惩罚"会冲掉刚夸的那一句。

### 模型输出格式

```json
{"reply": "哼，才不是在等你。", "emotion": "shy", "action": "look_away"}
```

解析有五层容错：` ```json ` 围栏 → 整段解析 → 括号配平扫描 → `literal_eval` 救单引号
→ 正则抠字段 → 原文兜底。模型输出格式错了会自动重试一次。

---

## 安全与隐私

| 问题 | 做法 |
|---|---|
| 自己回自己（死循环） | NapCat：`post_type != "message"` 挡 `message_sent`，再挡 `user_id == self_id`；官方通道天然无此问题 |
| 重复回复 | SQLite `INSERT OR IGNORE` 原子占位，**先占位再调模型**；键带 provider 前缀，两条通道互不干扰 |
| 刷屏被封 | 每会话最小间隔 + 每分钟上限 + 群聊 `mention` 模式 + 白名单 |
| 伪造请求 | 官方通道 Ed25519 验签；NapCat 通道可选 webhook secret |
| 签名预言机 | `op=13` 只接受「纯字母数字 token + 纯数字 ts」，伪造的 JSON body 签不出来 |
| 日志泄密 | `sanitize_log`：QQ 号 `12345***`、密钥 `sk-abc***`；聊天内容只留 `[文本 12 字 #a1b2c3]`；另有 logging Filter 兜底 |
| 密钥硬编码 | 全部走环境变量；`.env` / `*.db` / `vts_token.json` 在 `.gitignore` 里 |

另外：

- 只用**小号**，不用主号。
- 不读取本机真实 QQ 聊天数据库；需要上下文就靠会话内 3 轮短记忆。
- 所有测试都用脱敏假数据。
- 私密内容（`.env`、状态库、日志、私人人设）全部在 `.gitignore` 里，
  仓库只带空模板。发布前用 `git status --ignored` 复核一遍。

### 模型的物理隔离（发布前必读）

私人模型（「大鲸鲸」「小鲸鲸」）**不在项目目录里**。`static/models` 是一个
指向项目外的目录交接点（Junction）：

```
D:\deepseek-harness\qq-live2d-pet\static\models
      └─(Junction)→ D:\deepseek-harness\pet-models-private\
                        ├── haru\        官方示例模型
                        ├── shizuku\
                        └── whale_DS\    大鲸鲸 + 小鲸鲸（68.9 MB）
```

这样一来：

- 压缩项目、`git add -A`、丢给别人，都带不走模型真身（`static/models/` 也在 `.gitignore` 里）；
- 应用照常读 `/static/models/...`，路径一行都不用改——后端用
  `StaticFiles(..., follow_symlink=True)` 挂载，否则 Starlette 会把交接点当"越界"返回 404（踩过）；
- Electron 打包只装 `electron/` 目录，实测 `app.asar` 仅 0.1 MB，里面没有任何模型文件。

**换机器 / 重装后重建交接点**（先确认私有目录已就位）：

```bat
cd /d D:\deepseek-harness\qq-live2d-pet
mklink /J "static\models" "D:\deepseek-harness\pet-models-private"
```

**加密封存（发布/备份用）**：

```bat
backup_models.bat            :: 交互输密码，产物在 D:\deepseek-harness\
backup_models.bat E:\备份\鲸娘.7z
```

脚本 `backup_models.py` 用 py7zr 做 **AES-256 + 文件名加密**（`header_encryption=True`），
自检"带密码能读、不带密码打不开"。密码运行时手输，不写进脚本、不进日志——**丢了就解不开**。

---

## 开发

### 打包内置后端（`dist_backend/pet-backend.exe`）

桌面版的后端优先跑随包的 `dist_backend/pet-backend.exe`（PyInstaller 单文件）。
**只要动了 Python 侧任何一个文件**（`main.py` / `settings_api.py` / `llm_client.py` /
`prompt_engine.py` / `state_manager.py` …），就必须重打这个 exe——否则 exe 里还是旧代码，
源码能用的接口在打包版上会不一样（踩过一次：新加的 `ui.skin` 在旧 exe 上 POST 返回
400「没有需要保存的界面开关」，皮肤选择记不住）。

构建环境（本机实测）：**Python 3.10 + PyInstaller 6.22.3**，spec 在
`build_backend/pet-backend.spec`（入口 `../main.py`，hiddenimports 里带 uvicorn / dotenv / nacl）。

```powershell
cd D:\deepseek-harness\qq-live2d-pet
copy dist_backend\pet-backend.exe dist_backend\pet-backend.exe.bak      # 先留旧的
& "C:\Users\17877\AppData\Local\Programs\Python\Python310\python.exe" -m PyInstaller `
    build_backend\pet-backend.spec --noconfirm `
    --distpath dist_backend --workpath build_backend\_work
```

要点：

- 要用**装了 PyInstaller 的那个 Python**（系统 PATH 里的 `python` 可能是别的运行时，
  `-m PyInstaller` 会报 `No module named PyInstaller`）。
- `--distpath dist_backend` 直接把产物落到 `dist_backend\pet-backend.exe`，不用手工搬。
- `dist_backend/`、`build_backend/` 都在 `.gitignore` 里，exe 和 `.bak` 不入库。

打完自检（起在 8099，别撞 8080 上正跑的那个）：

```powershell
$env:PET_ROOT = "D:\deepseek-harness\qq-live2d-pet"
.\dist_backend\pet-backend.exe --host 127.0.0.1 --port 8099
```

```powershell
curl.exe http://127.0.0.1:8099/api/settings/ui
curl.exe -X POST -H "Content-Type: application/json" -d '{\"skin\":\"sprite\"}' http://127.0.0.1:8099/api/settings/ui
```

期望：GET 里带 `"skin":"live2d"`（没写过就是默认值），POST 返回
`{"ok":true,"restart_required":false,"ui":{...,"skin":"sprite"}}`；传 `{"skin":"nope"}`
应返回 400。

---

## 测试

四个测试文件都是**自给自足**的：不需要真 QQ、不需要真模型、不需要 VTS、不需要联网。

```bash
python test_main_flow.py    # NapCat 通道 13 项
python test_official.py     # 官方通道 14 项
python test_vts_fake.py     # VTS 协议 9 项
python test_settings.py     # 设置接口 24 项（用临时 .env，不碰你的真实配置）
```

`test_main_flow.py` 起一个假的 NapCat HTTP API + FastAPI TestClient，覆盖：
自己消息过滤、未 @ 不插嘴、@ 触发、幂等、私聊、纯图片跳过、叫名字唤醒、
模型崩溃时的兜底、VTS 挂掉仍回话、webhook 口令、限流。

`test_official.py` 用**真实的 Ed25519** 伪造平台请求，覆盖：
`op=13` 验证、验签通过/篡改失败、签名预言机防护、群/私聊发送格式、
被动回复 `msg_id`、token 缓存、通道开关、跨通道幂等隔离、日志脱敏。

`test_settings.py` 把 `PET_ENV_FILE` 指向临时目录，覆盖：Key 不回传明文、
云端强制 https、Key/URL/模型名的格式校验、写 .env 时不破坏其它行、
切到 Ollama 后状态跟着变、人设保存/自动备份/恢复默认、未知 provider 被拒。

`test_vts_fake.py` 手写了一个 WebSocket 假服务端（握手 + 帧解析），
覆盖鉴权、热键列表、触发热键、缺热键降级、断线重连、VTS 未开着也能优雅退出。

### 网页界面怎么手测（3 分钟）

```bash
python main.py            # 或 uvicorn main:app --port 8080
```

1. 打开 `http://127.0.0.1:8080/` —— 模型应该出现在上半屏，占位图消失。
2. `curl http://127.0.0.1:8080/api/status` —— 看 `llm_mode` 是 `real` 还是 `mock`。
3. 发一句「你今天开心吗」—— 回复上屏，模型脸部表情变化。
4. 点「喂饭」—— 出现「啊呜」，模型做吃东西的动作。
5. 控制台敲 `__pet.expressions()` —— 应返回 `["f00" … "f07"]`；
   敲 `petPlayEmotion('angry','none')` —— 皱眉张嘴，4 秒后回常态。
6. 打开 DevTools 的 Network，按 `model3` 过滤：请求地址应是
   `http://127.0.0.1:8080/static/models/haru/...`（本地），而不是 jsdelivr。

---

## 常见问题

**Q：侧边栏点了没反应（只有「写字」能出道具）？**
先按 `Ctrl+Alt+R` 重新加载页面——桌面版窗口开久了会抱着旧页面不放，
而后端改了 `index.html` 它自己是不知道的（这是最常见的"明明修好了却没反应"）。

还是在故障就按 F12 开控制台，敲这三行自检：

| 命令 | 作用 |
| --- | --- |
| `window.petMotionTable()` | 用 `console.table` 打出**当前模型真实的动作组/时长/全部表情名**（不是猜的） |
| `window.petBoardMap()` | 打出侧边栏每个按钮最终落到哪个动作组，以及该组「模型里有 / 没有」 |
| `window.petSelfTest()` | 依次把每个动作组播 1.2 秒，返回每组的成功/失败 |

点按钮时控制台会打 `[board] 按钮 pat → 动作候选 "Tap"` / `[board] 已发出：Tap`；
如果换成 `动作 [X] 播放失败，模型缺少该动作组（现有：…）`，就是动作名对不上，
去 `emotion_mapping.json` 里改对应模型那一套即可（改完刷新页面就生效，不用重启）。

还有一条命令行验证（走**真实鼠标事件**，比 JS 的 `element.click()` 更接近用户操作）：
`python debug_scripts/_cdp_probe.py pat bubble angry selfie`（需要先给窗口开调试端口：
`set PET_DEBUG_PORT=9333` 再启动 exe 或 `npm start`；**默认是关的**，见下面「调试端口」一节）。

### 调试端口（默认关闭）

桌宠窗口可以在启动时开一个 Chromium 调试端口，方便用脚本读引擎状态
（`currentGroup`、表情参数、控制台报错）——排查"点了没反应"时很有用。

**发布版默认关闭**：开着它，本机任何程序都能连上这个端口读页面内容（包括聊天记录），
所以只有你**显式设置**了环境变量才会开：

```bat
set PET_DEBUG_PORT=9333
鲸娘桌宠.exe            :: 或 npm start
```

不设 = 完全不开。开发时用 `python debug_scripts/_cdp_probe.py angry selfie` 这类脚本，
连的就是这个端口。

**Q：能收消息但发不出去？**
NapCat 的 **API 地址**（默认 3000）和 **webhook 地址**（默认 8080）填反了。
API 是"我去发消息"，webhook 是"它来推消息"。

**Q：官方通道一直 401？**
`OFFICIAL_APP_SECRET` 错、或者你在路由里重新序列化了 body（本项目已避免）。
另外确认 `X-Signature-Timestamp` 是**平台给的**，不是你生成的。

**Q：回调地址保存不了？**
必须公网 HTTPS + 端口 80/443/8080/8443；`op=13` 必须能正确回签名。

**Q：她一句话都不说？**
按顺序查：`/healthz` 是否 ok → 白名单是否把该会话挡了 → 群里是否 @ 了 →
日志里是否有 `限流丢弃` / `重复消息丢弃`。

**Q：VTS 没反应？**
VTS 里插件授权点过"允许"了吗？热键名字对得上吗？
`python vts_controller.py --list` 看实际热键名。

**Q：want 更省钱的调试？**
不填 `LLM_API_KEY`，全程 mock，链路上每段都能验。

**Q：填了 Key，网页还是一直说「Mock 兜底模式」？**
先看 `/api/status` 返回的 `llm_key_len` 和 `llm_hint`，它把原因写清楚了：

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `llm_key_len: 0`、`env_file_exists: false` | `.env` 根本不在项目目录（从别处启动） | 把 `.env` 放到 `main.py` 同级，或在本目录启动 |
| `llm_key_len: 0`、`env_file_exists: true` | 文件在但值是空的（`LLM_API_KEY=`） | 填上 Key；注意等号后**不要留空格和引号** |
| `llm_key_len: 49` 但页面还显示 mock | 页面是旧的（填 Key 之前打开的） | 等 15 秒会自动纠正，或按 F5 |
| 系统里另外设过同名变量 | 老逻辑里环境变量会覆盖 `.env` | 本项目已改用 `env_loader`：环境变量为空时由 `.env` 覆盖 |

`env_loader.py` 的存在就是为了这个：`dotenv` 默认"环境变量有就不覆盖"，
系统里只要残留一个空的 `LLM_API_KEY`，"填了 Key 却一直 Mock" 就会反复出现。

**Q：网页里模型只显示占位图 / 提示「模型加载失败」？**
先看提示框括号里的原因，再按顺序查：
`static/models/haru/haru_greeter_t03.model3.json` 是否还在（`ls static/models/haru`）→
`curl -I http://127.0.0.1:8080/static/models/haru/haru_greeter_t03.model3.json` 是否 200 →
浏览器控制台有没有 `[live2d]` 报错 →
`http://127.0.0.1:8080/static/vendor/pixi.min.js` 是否 200。
本项目自带模型与三个前端库，正常情况下不需要外网；被删了才会走 CDN 兜底。

**Q：明明填了 Key，网页还提示 Mock？**
`.env` 必须在**项目根目录**（和 `main.py` 同级），且改完要**重启**服务——
`llm_client` 在启动时读一次配置。启动日志里那行「大模型运行模式：…」就是权威答案；
也可以 `curl /api/status` 看 `llm_key` 是否显示「已配置（N 位）」。

**Q：表情和情绪对不上？**
haru 的文件名（F01~F08）比模型里的名字（f00~f07）大 1，改映射时别混。
换别的模型时，用 `__pet.expressions()` 查它的真实表情名。

---

## 致谢

> **<span style="color:#d0021b">视觉亲妈（模型素材作者 · 置顶致谢）</span>**
>
> - **<span style="color:#d0021b">神宫凉子 太太（B站）</span>** —— 「大鲸鲸」女仆装原版模型
> - **<span style="color:#d0021b">六青 太太（B站）</span>** —— 「小鲸鲸」Q 版 / 二头身模型
>
> 两位太太拥有模型的完整版权，模型**禁止二次分发**；本仓库不包含其
> moc3 / 贴图 / 动作文件，需要自己从作者处获取后放进 `static/models/`。

**核心指导：<span style="color:#d0021b">深海鲸娘</span>（唯一正牌官配）**

本项目的架构思路来自这些优秀的开源项目，特此致谢：

- **[AAAAGENT](https://github.com/phoiex/AAAAGENT)** —— 「输入分流 → 上下文组装（近期对话 + 记忆 + 情绪）→ 取得发送回执才继续」这条链路，直接决定了本项目的处理管线形状。
- **[N.E.K.O.](https://github.com/Project-N-E-K-O/N.E.K.O.)** —— 情绪与记忆如何在长期对话中保持连续，给了我很多启发。
- **[Soullink Emotion SDK](https://github.com/nanlingyin/Soullink-Emotion-SDK)** —— VAD 三维连续情绪 + 强度衰减 + 「情绪层 / Idle 层 / Reaction 层 / 说话层」的分层表现思路，本项目的双轨制来自这里。
- **dsh-live2d-pet** —— 「agent 状态 → 动作」的适配器设计，以及用宽松许可模型规避素材授权问题的做法。

以及：

> 数值不是装饰，是她的心情。表现不是表演，是她真的在生气。

---

## 许可证

[MIT](LICENSE) · **Copyright (c) 2026 深海鲸娘**

你可以自由使用、修改、分发、商用，只需保留版权声明与许可声明。

> 注意：本项目代码是 MIT，但 **Live2D 模型素材不是**。模型、贴图、动作文件各自遵循
> 其作者的许可（haru 是 Live2D 官方示例模型，可用于学习与测试，商用请自行确认），
> 替换模型前请先读那份许可。
>
> **官方原版「大鲸鲸」「小鲸鲸」禁止二次分发**：仓库只放加载代码与配置，不包含
> 两套模型的 moc3 / 贴图 / 动作文件（`static/models/` 已整体加入 `.gitignore`）。
> 使用请自行从作者（神宫凉子 / 六青）处获取，放进 `static/models/` 即可。

### 补充三条（容易踩的地方）

1. **SA 传染**：模型是 CC BY-NC-SA 4.0。**衍生作品必须继续用 NC-SA 发布**，不能改挂 MIT——包括格式转换、改贴图、加动作，以及**基于它训练的 LoRA**。
2. **署名要留全文**：BY 要求保留许可证文本，不只是写个名字。完整协议见 [`LICENSES/CC-BY-NC-SA-4.0.txt`](LICENSES/CC-BY-NC-SA-4.0.txt)，汇总见 [`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md)。
3. **Cubism SDK 是另一套许可**：播放 Live2D 依赖 Cubism SDK，它由 Live2D 公司单独授权（个人/小规模有免费额度，但有年营收门槛），与本项目 MIT、与模型 CC 协议互相独立。**模型许可干净 ≠ 软件整体干净。**

> 一句话：**代码可以随便用（MIT），模型不能替你商用（NC），改了也不能换许可（SA）。**

### 提交前自查

发布自己的 fork 之前，跑一遍：

```bash
git status --short          # 不应出现 .env / *.db / *token*.json / PERSONA_LOAD.txt
git status --ignored        # 确认上面这些确实在 ! 号那一列（被忽略）
```

`.gitignore` 已屏蔽：`.env` 及 `.env.*`（放行 `.env.example`）、`*.db`、`*.log`、
`vts_token.json`、`*_token.json`、`PERSONA_LOAD.txt`、`__pycache__/`、编辑器目录。
**API Key 一旦进了 git 历史，改回来也没用——它会留在提交里。**
