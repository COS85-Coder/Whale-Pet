# 桌面版（Electron）使用说明

Web 版已经能跑，这一层只负责把它变成"桌面上的一只鲸娘"：
透明背景、无边框、始终置顶、不占任务栏、点空白处能穿到桌面。

```
electron/
├── main.js        # 主进程：窗口 + 后端自动启动 + 托盘 + 快捷键
├── preload.js     # 桥：拖拽（画布/拖动胶囊/右键/Alt）+ 关闭键 + 智能开关鼠标穿透
├── package.json   # 依赖 + electron-builder 打包配置
├── .npmrc         # 国内镜像（Electron 本体 100+ MB）
└── assets/
    ├── icon.png   # 托盘图标
    └── icon.ico   # exe 图标
```

## 一、先决条件

后端（Python）必须先能跑起来——Electron 只是外壳，**不包含 Python 运行时**：

```bash
cd ..                      # 回到项目根目录
pip install -r requirements.txt
copy .env.example .env     # 填入 LLM_API_KEY 等
python -m uvicorn main:app --host 127.0.0.1 --port 8080
```

确认 `http://127.0.0.1:8080/healthz` 返回 `"ok": true` 就够了。
**这一步做完，后面的 `npm start` 会自动复用这个后端，不会重复启动。**

## 二、开发模式运行

```bash
cd electron
npm install
npm start
```

> `start` 脚本直接调 `node_modules\electron\dist\electron.exe`，**不经过 PATH 里的 node**。
> 因为有些工具（IDE、自动化外壳）会把 `node` 换成包装器，`electron .` 会因此起不来。
> macOS / Linux 用 `npm run start:posix`（同一个窗口，只是可执行文件名不同）。

`npm start` 做的事：先探 `127.0.0.1:8080/healthz`，通就直接开窗口；
不通就自己 `spawn` 一个 `python -m uvicorn main:app`（30 秒内没就绪会换 `py`/`python3` 再试）。

> 如果 `npm install` 时报 `electron` 的 postinstall 被拦（npm 11 的 allow-scripts），
> 手动补一步：`node node_modules\electron\install.js`（记得设 `ELECTRON_MIRROR`，见 `.npmrc`）。

## 三、打包成 .exe

```bash
cd electron
npm run build              # 安装版 + 便携版，产物在 electron/dist/
npm run build:portable     # 只出便携版（单个 exe，双击即用）
```

产物（实测大小）：

- `dist/鲸娘桌宠-0.1.0-安装版.exe`（78 MB，NSIS，可自选安装目录、建快捷方式）
- `dist/鲸娘桌宠-0.1.0-便携版.exe`（78 MB，免安装）
- `dist/win-unpacked/`（免安装目录版，调试用，双击里面的 `鲸娘桌宠.exe` 就能跑）

### 打包卡住 / 报 ERR_ELECTRON_BUILDER_CANNOT_EXECUTE

electron-builder 打包时会去 GitHub 下 `winCodeSign`、`nsis` 这些工具包，
国内经常连不上（报 `wsarecv` / `connection attempt failed`）。
`.npmrc` 里的镜像只对 `npm install` 生效，打包这一段要单独给环境变量：

```powershell
# PowerShell
$env:ELECTRON_BUILDER_BINARIES_MIRROR="https://npmmirror.com/mirrors/electron-builder-binaries/"
npm run build
```

```bash
# bash / zsh
export ELECTRON_BUILDER_BINARIES_MIRROR=https://npmmirror.com/mirrors/electron-builder-binaries/
npm run build
```

第一次打包会顺带下 115 MB 的 Electron 本体，慢是正常的。

### 报 `Unknown argument: …\electron-builder\cli.js`

说明 PATH 里的 `node` 是个包装器（不是真 node），把参数转发错了。用真 node 直调：

```powershell
& "C:\Program Files\nodejs\node.exe" node_modules\electron-builder\cli.js --win
```

> **注意**：打包出来的是**外壳**，不含 Python 和后端代码。
> 双击 exe 后，它会去 `PET_ROOT` 指定的目录（默认 = exe 所在目录）找 `main.py` 并拉起。
> 所以给别人的发布包应该是：`鲸娘桌宠.exe` + 整个项目目录（含 `.venv`）。
> 想让别人免装 Python，下一步得用 PyInstaller 把后端打成 `main.exe`，
> 再把 `main.js` 里的 spawn 目标换成它——这一步还没做。

## 四、窗口行为

| 行为 | 说明 |
| --- | --- |
| 拖动 | 按住**模型画布**（她的身体）直接拖；按钮行里常驻的「✥ 拖动」胶囊（`.pet-drag-zone`）也能拖；**Alt+左键**、右键拖始终可用 |
| 拖起来会哭 | 一旦进入拖拽，模型立刻停 Idle、播"哭"表情；松手擦掉眼泪、播"擦眼泪/拍拍胸口"（没有则用 Tap），约 2.2 秒后回 Idle |
| 底部布局 | 画布（`flex:1` + `overflow:hidden`）→ 状态面板 → 按钮行，纵向三段固定顺序；画布再小也只在自己框里缩放，模型压不到状态条 |
| 一键变身 | 换大鲸鱼时窗口自动长高（800 → 940，夹在屏幕工作区内），换回小鲸鱼自动收回 |
| 鼠标穿透 | 指着聊天框/输入框/按钮/模型画布 → 自动可点；指着其它空白 → 自动穿透到桌面 |
| 退出 | 右上角 ✕（悬停才显示）、托盘右键「退出」、或 `Ctrl+Alt+Q` |
| 显示/隐藏 | 双击托盘图标，或托盘菜单 |
| 开发者工具 | `Ctrl+Alt+D`，或托盘菜单 |
| 重新加载页面 | `Ctrl+Alt+R`，或托盘菜单「重新加载页面」。**改了 `index.html` 之后按一下就生效，不用重启 exe**（页面是后端实时读磁盘的） |
| 置顶 | 默认置顶，托盘里没关掉这一项；想临时取消用 `petDesktop.setAlwaysOnTop(false)` |

## 五、环境变量

| 变量 | 作用 | 默认 |
| --- | --- | --- |
| `PET_ROOT` | 后端工程根目录（有 `main.py` 的那层） | 开发时 = `electron/..`；打包后 = exe 所在目录 |
| `PET_PYTHON` | python.exe 的绝对路径 | `python` → `py` |
| `PET_PORT` | 后端端口 | `8080` |

例子（PowerShell）：

```powershell
$env:PET_ROOT = "D:\deepseek-harness\qq-live2d-pet"
$env:PET_PYTHON = "D:\deepseek-harness\qq-live2d-pet\.venv\Scripts\python.exe"
npm start
```

## 六、常见问题

**Q：窗口全黑 / 一片白？**
`transparent: true` 在少数老显卡 + Windows 缩放 125% 下会出问题。
先把 `main.js` 里的 `transparent` 改 `false` 试，确认是透明通道的锅再调。

**Q：点不到聊天框？**
穿透状态卡住了。托盘菜单选「鼠标穿透：关」，或在页面控制台跑
`window.petDesktop.setPassthrough(false)`。

**Q：后端起不来？**
看终端里的 `[backend]` 日志，它会打印试过的 python 和工程目录。
最常见两种：`PET_ROOT` 指错、`python` 不在 PATH。

**Q：任务栏没有图标，怎么退出？**
这是故意的（`skipTaskbar: true`）。用托盘图标右键，或 `Ctrl+Alt+Q`。

**Q：`npm start` 报 `Cannot read properties of undefined (reading 'isPackaged')`？**
环境里被设了 `ELECTRON_RUN_AS_NODE=1`（一些自动化工具会这么干），electron 会退化成纯 node。
`Remove-Item Env:ELECTRON_RUN_AS_NODE` 再启动；`main.js` 顶部已经加了这句提示。
