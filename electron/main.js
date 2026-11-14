// Electron 主进程：透明 / 无边框 / 置顶 / 不占任务栏 / 空白处鼠标穿透
//
// 它只做四件事：
//   1. 先启动本地静态前端，FastAPI 在后台异步拉起
//   2. 开一个透明、置顶、无边框的窗口，先显示 Live2D
//   3. 把鼠标穿透/退出这类窗口操作暴露给页面（见 preload.js）
//   4. 提供托盘菜单：显示/隐藏、重启后端、退出（无边框窗口没有关闭按钮，必须留退路）

// 有些终端/自动化环境会全局设 ELECTRON_RUN_AS_NODE=1，那样 electron.exe 会退化成
// 纯 node（require('electron') 拿不到 app），报错完全看不懂。这里提前拦一下。
if (process.env.ELECTRON_RUN_AS_NODE) {
  console.error(
    '[electron] 检测到 ELECTRON_RUN_AS_NODE=1，electron 会被当成普通 node 运行。\n' +
    '           先清掉这个变量再启动：PowerShell 里 `Remove-Item Env:ELECTRON_RUN_AS_NODE`'
  );
  process.exit(1);
}

const { app, BrowserWindow, Tray, Menu, ipcMain, nativeImage, screen, shell } = require('electron');
const path = require('node:path');
const http = require('node:http');
const { spawn, spawnSync } = require('node:child_process');

// 调试端口**默认关闭**：开着它等于把页面（含聊天记录）交给本机任何程序，
// 甚至能被浏览器里的脚本连上去偷看。只有显式设了 PET_DEBUG_PORT 才开：
//   set PET_DEBUG_PORT=9333 && 鲸娘桌宠.exe
// 只想调接口、不想要调试端口：什么都不用设（默认就是关的）。
const DEBUG_PORT = (process.env.PET_DEBUG_PORT || '').trim();
if (DEBUG_PORT) {
  app.commandLine.appendSwitch('remote-debugging-port', DEBUG_PORT);
  app.commandLine.appendSwitch('remote-allow-origins', '*');
}

const HOST = '127.0.0.1';
const PORT = Number(process.env.PET_PORT || 8080);
const BASE_URL = `http://${HOST}:${PORT}`;

// 后端工程根目录（里面有 main.py）。打包后默认取 exe 同级的上一级；
// 想手动指：set PET_ROOT=D:\deepseek-harness\qq-live2d-pet
const PROJECT_ROOT = (() => {
  const env = (process.env.PET_ROOT || '').trim();
  // 打包后**默认不认** PET_ROOT：开发机常把它设成工程目录，而工程目录里有
  // 私人人设（PERSONA_LOAD.txt）、.env 密钥、聊天库——打包版要是照着它跑，
  // 等于把开发者的私人档案带进"内测版"。真需要指，显式设 PET_ALLOW_ROOT=1。
  const allowEnv = !app.isPackaged || (process.env.PET_ALLOW_ROOT || '') === '1';
  if (env && allowEnv) return env;
  if (env && !allowEnv) {
    console.warn('[backend] 忽略 PET_ROOT（打包版默认不认，防止误用开发机目录）：', env);
  }
  if (!app.isPackaged) return path.join(__dirname, '..');
  // 打包后：网页/配置随包放在 resources/app（见 package.json 的 extraResources）
  const bundled = path.join(process.resourcesPath, 'app');
  try {
    if (require('node:fs').existsSync(path.join(bundled, 'index.html'))) return bundled;
  } catch { /* ignore */ }
  return path.dirname(process.execPath);
})();

const WINDOW_WIDTH = 460;
const WINDOW_HEIGHT = 800;

let win = null;
let tray = null;
let backendChild = null;     // 只有我们自己拉起来的才负责关掉
let frontendServer = null;
let frontendUrl = '';
let backendEnsurePromise = null;
let quitting = false;

// --------------------------------------------------------------------------- //
// 后端探活 / 启动
// --------------------------------------------------------------------------- //

/** 探一次 /healthz，200 就算活着。 */
function pingBackend(timeoutMs = 900) {
  return new Promise((resolve) => {
    const req = http.get(`${BASE_URL}/healthz`, { timeout: timeoutMs }, (res) => {
      res.resume();
      resolve(res.statusCode === 200);
    });
    req.on('timeout', () => { req.destroy(); resolve(false); });
    req.on('error', () => resolve(false));
  });
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** 等后端就绪，最多等 timeoutMs。 */
async function waitForBackend(timeoutMs = 30000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await pingBackend()) return true;
    await sleep(500);
  }
  return false;
}

/**
 * 随包附带的后端 exe（PyInstaller 打出来的 pet-backend.exe）。
 * 有它就不用装 Python —— 这是发给朋友时的默认路径。
 * 查找顺序：PET_BACKEND_EXE 环境变量 → 打包内 resources/backend → 开发时的 dist_backend。
 */
function bundledBackendExe() {
  const env = (process.env.PET_BACKEND_EXE || '').trim();
  const candidates = [];
  if (env) candidates.push(env);
  if (app.isPackaged) {
    candidates.push(path.join(process.resourcesPath, 'backend', 'pet-backend.exe'));
  } else {
    candidates.push(path.join(__dirname, '..', 'dist_backend', 'pet-backend.exe'));
  }
  for (const p of candidates) {
    try {
      if (p && require('node:fs').existsSync(p)) return p;
    } catch { /* ignore */ }
  }
  return '';
}

/** 直接跑随包后端 exe：参数里带 host/port，cwd 指向工程目录（它按 exe 旁边找 index.html）。 */
function spawnBundledBackend(exe) {
  return new Promise((resolve) => {
    let child;
    try {
      child = spawn(exe, ['--host', HOST, '--port', String(PORT)], {
        cwd: PROJECT_ROOT,
        windowsHide: true,
        stdio: 'ignore',
        // 后端 exe 在 resources/backend，网页和模型在 resources/app，
        // 用 PET_ROOT 告诉它去哪儿读 index.html / static / .env
        env: { ...process.env, PET_ROOT: PROJECT_ROOT, PET_HOST: HOST, PET_PORT: String(PORT) },
      });
    } catch (err) {
      resolve({ ok: false, error: String(err) });
      return;
    }
    let settled = false;
    const fail = (err) => {
      if (settled) return;
      settled = true;
      resolve({ ok: false, error: String(err) });
    };
    child.on('error', fail);
    child.on('exit', (code) => {
      if (code !== 0 && code !== null) fail(`内置后端退出，code=${code}`);
    });
    setTimeout(() => {
      if (settled) return;
      settled = true;
      backendChild = child;
      resolve({ ok: true, child });
    }, 1200);
  });
}

/** 找可用的 python：优先 PET_PYTHON，其次 python / py / python3。 */
function pythonCandidates() {
  const env = (process.env.PET_PYTHON || '').trim();
  const list = env ? [env] : [];
  if (process.platform === 'win32') {
    list.push('python', 'py');
  } else {
    list.push('python3', 'python');
  }
  return list;
}

function spawnBackendWith(exe) {
  return new Promise((resolve) => {
    const args = ['-m', 'uvicorn', 'main:app', '--host', HOST, '--port', String(PORT)];
    let child;
    try {
      child = spawn(exe, args, {
        cwd: PROJECT_ROOT,
        windowsHide: true,
        stdio: 'ignore',            // 后端日志想看得清就改成 'inherit'
        env: { ...process.env },
      });
    } catch (err) {
      resolve({ ok: false, error: String(err) });
      return;
    }
    let settled = false;
    const fail = (err) => {
      if (settled) return;
      settled = true;
      resolve({ ok: false, error: String(err) });
    };
    child.on('error', fail);        // 比如没装 python，这里会 ENOENT
    child.on('exit', (code) => {
      if (code !== 0 && code !== null) fail(`后端进程退出，code=${code}`);
    });
    // spawn 成功与否要等一下才知道（ENOENT 是异步的）
    setTimeout(() => {
      if (settled) return;
      settled = true;
      backendChild = child;
      resolve({ ok: true, child });
    }, 1200);
  });
}

/**
 * 保证后端在跑：
 *   已经活着 → 直接用（可能是你自己在终端开的，那就别去管它）
 *   没活着 → 依次试 python / py / python3 拉起来，等 /healthz 200
 */
async function ensureBackend() {
  if (await pingBackend()) {
    console.log('[backend] 已在运行：', BASE_URL);
    return { ok: true, spawned: false };
  }
  console.log('[backend] 没探到，尝试启动…  工程目录：', PROJECT_ROOT);

  // ① 随包后端 exe（不需要 Python）
  const bundled = bundledBackendExe();
  if (bundled) {
    console.log('[backend] 使用内置后端：', bundled);
    const res = await spawnBundledBackend(bundled);
    if (res.ok) {
      if (await waitForBackend(40000)) {
        console.log('[backend] 内置后端就绪');
        return { ok: true, spawned: true };
      }
      console.log('[backend] 内置后端起来了但 /healthz 不通，改用 Python 再试');
      try { res.child.kill(); } catch { /* ignore */ }
      backendChild = null;
    } else {
      console.log('[backend] 内置后端启动失败：', res.error);
    }
  }

  // ② 退化：系统 Python + uvicorn（开发机 / 没有内置 exe 时）
  for (const exe of pythonCandidates()) {
    const res = await spawnBackendWith(exe);
    if (!res.ok) {
      console.log(`[backend] ${exe} 启动失败：${res.error}`);
      continue;
    }
    console.log(`[backend] 已用 ${exe} 拉起，等待就绪…`);
    if (await waitForBackend(30000)) {
      console.log('[backend] 就绪');
      return { ok: true, spawned: true };
    }
    console.log(`[backend] ${exe} 起来了但 /healthz 一直不通，换个试试`);
    try { res.child.kill(); } catch { /* ignore */ }
    backendChild = null;
  }
  return { ok: false, spawned: false };
}

function ensureBackendOnce() {
  if (!backendEnsurePromise) {
    backendEnsurePromise = ensureBackend().finally(() => { backendEnsurePromise = null; });
  }
  return backendEnsurePromise;
}

function startBackendInBackground() {
  ensureBackendOnce().then((res) => {
    if (res.ok) return;
    console.warn('[backend] 启动未成功，5 秒后重试；前端和模型继续运行');
    const timer = setTimeout(startBackendInBackground, 5000);
    if (timer.unref) timer.unref();
  }).catch((err) => {
    console.error('[backend] 后台启动异常：', err);
    const timer = setTimeout(startBackendInBackground, 5000);
    if (timer.unref) timer.unref();
  });
}

// 先由 Electron 提供本地静态页面，再把 API 请求代理到 FastAPI。
// 这样 PIXI/Live2D 不必等后端完成冷启动，也避免 file:// 下的跨域和根路径问题。
function startFrontendServer() {
  if (frontendServer && frontendUrl) return Promise.resolve(frontendUrl);

  const staticRoot = path.resolve(PROJECT_ROOT, 'static');
  const indexPath = path.resolve(PROJECT_ROOT, 'index.html');
  const mimeTypes = {
    '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8', '.json': 'application/json; charset=utf-8',
    '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
    '.webp': 'image/webp', '.svg': 'image/svg+xml', '.ico': 'image/x-icon',
    '.woff': 'font/woff', '.woff2': 'font/woff2', '.ttf': 'font/ttf'
  };

  frontendServer = http.createServer((req, res) => {
    let pathname;
    try { pathname = decodeURIComponent(new URL(req.url, 'http://127.0.0.1').pathname); }
    catch { res.writeHead(400).end('Bad Request'); return; }

    if (pathname === '/api/status') {
      const statusReq = http.get(`${BASE_URL}/healthz`, { timeout: 1200 }, (statusRes) => {
        const chunks = [];
        statusRes.on('data', (chunk) => chunks.push(chunk));
        statusRes.on('end', () => {
          try {
            const health = JSON.parse(Buffer.concat(chunks).toString('utf8'));
            const configured = health.llm !== 'mock';
            const payload = JSON.stringify({
              ok: true, ready: true,
              llm_mode: configured ? 'real' : 'mock',
              llm_configured: configured,
              llm_hint: configured ? 'LLM 后端已连接' : '当前使用 Mock 兜底模式'
            });
            res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
            res.end(payload);
          } catch {
            res.writeHead(503, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
            res.end(JSON.stringify({ ok: false, ready: false }));
          }
        });
      });
      statusReq.on('timeout', () => statusReq.destroy());
      statusReq.on('error', () => {
        if (!res.headersSent) {
          res.writeHead(503, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
          res.end(JSON.stringify({ ok: false, ready: false, detail: '本鲸娘还在苏醒中，请稍等…' }));
        }
      });
      return;
    }

    if (pathname === '/api' || pathname.startsWith('/api/') || pathname.startsWith('/pet/') || pathname === '/healthz') {
      const proxyReq = http.request({
        hostname: HOST, port: PORT, path: req.url, method: req.method,
        headers: { ...req.headers, host: `${HOST}:${PORT}` }
      }, (proxyRes) => {
        res.writeHead(proxyRes.statusCode || 502, proxyRes.headers);
        proxyRes.pipe(res);
      });
      proxyReq.on('error', () => {
        if (!res.headersSent) {
          res.writeHead(503, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
          res.end(JSON.stringify({ detail: '本鲸娘还在苏醒中，请稍等…' }));
        }
      });
      req.pipe(proxyReq);
      return;
    }

    let filePath;
    if (pathname === '/' || pathname === '/index.html') {
      filePath = indexPath;
    } else if (pathname === '/emotion_mapping.json') {
      filePath = path.resolve(PROJECT_ROOT, 'emotion_mapping.json');
    } else if (pathname.startsWith('/static/')) {
      filePath = path.resolve(staticRoot, pathname.slice('/static/'.length));
      if (!filePath.startsWith(staticRoot + path.sep)) {
        res.writeHead(403).end('Forbidden');
        return;
      }
    } else {
      res.writeHead(404).end('Not Found');
      return;
    }

    const fs = require('node:fs');
    const stream = fs.createReadStream(filePath);
    stream.on('error', () => {
      if (!res.headersSent) res.writeHead(404).end('Not Found');
    });
    stream.on('open', () => {
      res.writeHead(200, {
        'Content-Type': mimeTypes[path.extname(filePath).toLowerCase()] || 'application/octet-stream',
        'Cache-Control': filePath === indexPath ? 'no-store' : 'public, max-age=86400'
      });
    });
    stream.pipe(res);
  });

  return new Promise((resolve, reject) => {
    frontendServer.once('error', reject);
    frontendServer.listen(0, HOST, () => {
      const address = frontendServer.address();
      frontendUrl = `http://${HOST}:${address.port}/`;
      console.log('[frontend] 本地页面服务就绪：', frontendUrl);
      resolve(frontendUrl);
    });
  });
}

function stopBackend() {
  if (!backendChild) return;
  try {
    backendChild.kill();
    console.log('[backend] 已关闭我们拉起的后端进程');
  } catch (err) {
    console.log('[backend] 关闭失败：', err);
  }
  backendChild = null;
}

/** 谁在监听 PORT？返回 pid 列表（Windows 用 netstat 反查，兼容"后端是别处拉起的"）。 */
function pidsListeningOn(port) {
  const pids = new Set();
  try {
    const args = process.platform === 'win32' ? ['-ano', '-p', 'TCP'] : ['-tlnp'];
    const out = (spawnSync('netstat', args, { encoding: 'utf8', windowsHide: true }).stdout || '');
    out.split(/\r?\n/).forEach((line) => {
      if (!line.trim()) return;
      if (!line.includes(':' + port)) return;
      if (process.platform === 'win32' && !/LISTENING/i.test(line)) return;
      // Windows:  Proto  LocalAddress  ForeignAddress  State  PID
      const cols = line.trim().split(/\s+/);
      const pid = process.platform === 'win32' ? cols[cols.length - 1] : (cols[cols.length - 1] || '').split('/')[0];
      if (pid && /^\d+$/.test(pid) && pid !== '0' && pid !== String(process.pid)) pids.add(pid);
    });
  } catch (err) {
    console.log('[backend] netstat 探测失败：', err && err.message);
  }
  return [...pids];
}

function killPid(pid, why) {
  try {
    if (process.platform === 'win32') {
      spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], { windowsHide: true });
    } else {
      process.kill(Number(pid), 'SIGTERM');
    }
    console.log(`[backend] 已结束 pid ${pid}（${why}）`);
  } catch (err) {
    console.log(`[backend] 结束 pid ${pid} 失败：`, err && err.message);
  }
}

/**
 * 重启后端：我们 spawn 的用自己的 pid 杀；不是我们拉起的（比如你在终端开的）
 * 就按监听端口反查 pid 再杀 —— 之前"重启后端点了没反应"就是只 kill 了 client 句柄，
 * 真正的 uvicorn 进程还在，端口一直占着，于是 ensureBackend() 认为"已在运行"直接返回。
 */
async function restartBackend() {
  console.log('[backend] 后端正在重启…');
  const ours = backendChild && backendChild.pid;
  if (ours) killPid(ours, '我们拉起的后端');
  stopBackend();

  // 等一小会儿，让端口真正释放
  await sleep(400);

  let foreign = pidsListeningOn(PORT);
  for (let attempt = 0; attempt < 3 && foreign.length; attempt++) {
    foreign.forEach((pid) => killPid(pid, `占用 ${PORT} 端口的进程`));
    await sleep(600);
    foreign = pidsListeningOn(PORT);
  }
  if (foreign.length) console.log(`[backend] 端口 ${PORT} 仍被占用：`, foreign);

  const res = await ensureBackendOnce();
  console.log('[backend] 重启完成：', res.ok ? (res.spawned ? '已重新拉起' : '已有可用后端') : '失败');
  if (win) win.loadURL(frontendUrl || BASE_URL);
  return res;
}

// --------------------------------------------------------------------------- //
// 窗口
// --------------------------------------------------------------------------- //

let largeMode = false;
let normalWindowBounds = null;
let enforcingLargeBounds = false;

function createWindow() {
  // 常态使用紧凑窗口，按住模型身体即可拖动窗口；放大态再扩展到工作区。
  const wa = screen.getPrimaryDisplay().workArea;
  const width = Math.min(460, wa.width);
  const height = Math.min(800, wa.height);
  const x = Math.round(wa.x + wa.width - width - 24);
  const y = Math.round(wa.y + wa.height - height - 24);

  win = new BrowserWindow({
    width, height, x, y,
    transparent: true,          // 透明背景：只留模型和聊天卡片
    backgroundColor: '#00000000',  // 关键：透明底（只写 transparent 在某些显卡/系统上会变黑）
    frame: false,               // 无边框：没有标题栏
    resizable: false,
    hasShadow: false,           // 不要窗口阴影，否则透明区会有一圈灰边
    roundedCorners: false,      // 不要系统圆角卡片（macOS 生效，Windows 忽略）
    alwaysOnTop: true,
    skipTaskbar: true,          // 不占任务栏
    fullscreenable: false,
    maximizable: false,
    minimizable: true,
    show: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,   // 页面拿不到 node，只能用 preload 暴露的那几个
      nodeIntegration: false,
      backgroundThrottling: false,  // 窗口失焦时别把动画/轮询冻住
    },
  });

  // 关键：默认「鼠标穿透」，点空白处 = 点到桌面上的东西
  // forward: true 让页面仍能收到 mousemove，用来判断"现在是不是指着可点的东西"
  win.setIgnoreMouseEvents(true, { forward: true });
  win.setAlwaysOnTop(true, 'screen-saver');
  win.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });

  win.once('ready-to-show', () => win.show());
  win.on('move', () => {
    if (!largeMode || enforcingLargeBounds || !win || win.isDestroyed()) return;
    try {
      const { workArea } = screen.getDisplayMatching(win.getBounds());
      const b = win.getBounds();
      if (b.x !== workArea.x || b.y !== workArea.y || b.width !== workArea.width || b.height !== workArea.height) {
        enforcingLargeBounds = true;
        safeSetBounds({ x: workArea.x, y: workArea.y, width: workArea.width, height: workArea.height });
        enforcingLargeBounds = false;
      }
    } catch (err) {
      console.error('[window] move 事件强制回位异常:', err && err.message);
      enforcingLargeBounds = false;
    }
  });
  win.on('closed', () => { win = null; });

  // 页面里的外链一律丢给系统浏览器，别在桌宠窗口里开
  win.webContents.setWindowOpenHandler(({ url }) => {
    require('electron').shell.openExternal(url);
    return { action: 'deny' };
  });

  return win;
}

async function loadApp() {
  frontendUrl = await startFrontendServer();
  startBackendInBackground();
  await win.loadURL(frontendUrl);
}

// --------------------------------------------------------------------------- //
// 托盘（无边框窗口唯一的退路）
// --------------------------------------------------------------------------- //

function createTray() {
  const iconPath = path.join(__dirname, 'assets', 'icon.png');
  let img = nativeImage.createFromPath(iconPath);
  if (img.isEmpty()) {
    // 图标丢了也不许崩：用 1x1 透明图占位
    img = nativeImage.createFromDataURL(
      'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8AAAwAB/AH0kAAAAABJRU5ErkJggg=='
    );
  }
  tray = new Tray(img.resize({ width: 32, height: 32 }));
  tray.setToolTip('鲸娘桌宠（右键菜单）');
  refreshTrayMenu();
  tray.on('double-click', () => win && (win.isVisible() ? win.hide() : win.show()));
}

// 托盘菜单要能反映"强制穿透"的当前状态，所以单独抽出来，状态一变就重建
function refreshTrayMenu() {
  if (!tray) return;
  const menu = Menu.buildFromTemplate([
    {
      label: '⚙ 打开设置面板',
      click: () => {
        if (!win) return;
        if (!win.isVisible()) win.show();
        setForcePassthrough(false);
        setPassthrough(false);
        win.webContents.send('settings:open');
      },
    },
    {
      label: '🍚 喂饭',
      click: () => {
        if (!win) return;
        if (!win.isVisible()) win.show();
        setForcePassthrough(false);
        setPassthrough(false);
        win.webContents.send('pet:feed');
      },
    },
    {
      label: '👻 隐藏 / 显示桌宠',
      click: () => {
        if (!win) return;
        win.isVisible() ? win.hide() : win.show();
      },
    },
    { type: 'separator' },
    {
      // 真·强制穿透：开着的时候鼠标完全穿过窗口，自动探针不许覆盖
      label: '🔒 强制鼠标穿透（Ctrl+Shift+P 解除）',
      type: 'checkbox',
      checked: forcePassthrough,
      click: (item) => setForcePassthrough(item.checked),
    },
    {
      // 救命档：整窗可点，用来从"穿透点不到"里救回来
      label: '🖱️ 锁定窗口可点（自动切换暂停）',
      click: () => togglePassthrough(),
    },
    { type: 'separator' },
    { label: '❌ 退出程序', click: () => quitApp() },
  ]);
  tray.setContextMenu(menu);
}

function setPassthrough(ignore) {
  if (!win) return;
  if (forcePassthrough) return;             // 手动穿透锁定期间，别的路径不许改窗口穿透
  if (draggingWin && ignore) return;        // 拖拽窗口期间不允许被改回穿透
  win.setIgnoreMouseEvents(!!ignore, { forward: true });
  // 通知页面同步状态，免得 hover 逻辑把它又改回去
  win.webContents.send('passthrough:state', !!ignore);
}

function quitApp() {
  quitting = true;
  stopBackend();
  app.quit();
}

// --------------------------------------------------------------------------- //
// IPC
// --------------------------------------------------------------------------- //

ipcMain.on('win:ignore', (_evt, ignore) => {
  if (!win || win.isDestroyed()) return;
  if (forcePassthrough) return;          // 手动锁定期间，自动判决一律作废
  win.setIgnoreMouseEvents(!!ignore, { forward: true });
});

// 页面说"我现在有面板开着，别让穿透探针插手"：true = 锁死可点
ipcMain.on('win:ui-lock', (_evt, on) => {
  uiLock = !!on;
  if (!win || win.isDestroyed()) return;
  if (uiLock) {
    try { win.setIgnoreMouseEvents(false, { forward: true }); } catch { /* ignore */ }
  }
});

// 手动逃生开关（右键菜单 / 托盘）
//   自动档：光标指着 UI 才可点，其余时候穿透
//   锁定档：整窗不穿透，怎么点都有反应（自动逻辑卡死时的救命档）
let manualPassthrough = false;
// 页面侧 UI 锁（右键菜单/设置面板开着）：40ms 光标探针不许把窗口打回穿透，
// 否则菜单刚弹出来、光标稍微偏一点就被判"离开窗口"→ setIgnoreMouseEvents(true)
// → 菜单项点一下直接漏到桌面。
let uiLock = false;

// --------------------------------------------------------------------------- //
// 手动优先锁定：强制穿透（Manual Lock）                                       //
//   和上面那个"锁定可点"相反 —— 这个是"整窗彻底穿透"，鼠标怎么移都不会被    //
//   40ms 探针 / 页面 hover 判定打回可点。只能靠 Ctrl+Shift+P 或托盘解除，      //
//   否则一旦开启，窗口就收不到任何点击，连右键菜单都点不开（防死锁靠快捷键）。 //
// --------------------------------------------------------------------------- //
let forcePassthrough = false;
// 锁定时唯一的例外：光标停在小锁按钮上 → 临时把窗口变回可点，移开立刻恢复穿透
let lockHover = false;

function setForcePassthrough(on) {
  forcePassthrough = !!on;
  lockHover = false;
  if (win && !win.isDestroyed()) {
    if (forcePassthrough) {
      draggingWin = false;              // 清掉可能残留的拖拽态
      manualPassthrough = false;        // 两种手动档互斥，免得状态打架
      uiLock = false;
      try { win.setIgnoreMouseEvents(true, { forward: true }); } catch { /* ignore */ }
    } else {
      try { win.setIgnoreMouseEvents(false, { forward: true }); } catch { /* ignore */ }
    }
    // 页面必须知道锁开了：它的 hover 判定第一步就会 return，不再发 win:ignore
    try { win.webContents.send('passthrough:manual', forcePassthrough); } catch { /* ignore */ }
    try { win.webContents.send('passthrough:state', forcePassthrough); } catch { /* ignore */ }
  }
  refreshTrayMenu();
  console.log('[passthrough] 强制穿透 ->', forcePassthrough ? 'ON（Ctrl+Shift+P 解除）' : 'OFF');
}

function toggleForcePassthrough() {
  setForcePassthrough(!forcePassthrough);
}

ipcMain.on('win:manual-passthrough', (_evt, on) => setForcePassthrough(on));
ipcMain.on('win:toggle-manual-passthrough', () => toggleForcePassthrough());

// 页面判定"光标正停在小锁按钮上"：锁定时唯一允许的交互例外
ipcMain.on('win:lock-hover', (_evt, on) => {
  if (!win || win.isDestroyed() || !forcePassthrough) return;
  lockHover = !!on;
  try { win.setIgnoreMouseEvents(!lockHover, { forward: true }); } catch { /* ignore */ }
  console.log('[passthrough] 小锁例外 ->', lockHover ? '临时可点' : '恢复穿透');
});

function togglePassthrough() {
  if (forcePassthrough) return;          // 强制穿透锁着的时候，别用"可点"档去覆盖它
  manualPassthrough = !manualPassthrough;
  if (win && !win.isDestroyed()) {
    if (manualPassthrough) {
      draggingWin = false;                       // 清掉可能残留的拖拽态
      try { win.setIgnoreMouseEvents(false); } catch { /* ignore */ }
    }
    win.webContents.send('win:passthrough-state', manualPassthrough);
    win.webContents.send('passthrough:state', false);
  }
  console.log('[passthrough] 手动切换 ->', manualPassthrough ? "锁定可点" : "自动");
}

ipcMain.on('win:toggle-passthrough', () => togglePassthrough());

// --------------------------------------------------------------------------- //
// 光标轮询：穿透死锁的解药
//   Windows 上窗口一旦 WS_EX_TRANSPARENT，系统就不再派发 mousemove，
//   页面于是永远不知道自己"被指着"，也就永远关不掉穿透（整个窗口变成贴图）。
//   这里用主进程轮询系统光标，把"窗口内坐标"推给页面，页面用 elementFromPoint
//   自己判命中，再经 win:ignore 把穿透状态打回来。
//   只在光标落在窗口矩形内时才推（40ms 一次，几乎不耗电）。
// --------------------------------------------------------------------------- //
let cursorTimer = null;
let cursorInside = false;

function startCursorProbe() {
  if (cursorTimer) return;
  cursorTimer = setInterval(() => {
    if (!win || win.isDestroyed() || !win.isVisible()) return;
    // 注意：手动穿透锁开着时**不能**直接 return —— 左上角小锁要靠坐标判命中，
    // 命中它的时候要临时解除穿透让用户点得到。这里只停止"自动恢复"的写入。
    let point;
    try { point = screen.getCursorScreenPoint(); } catch (_) { return; }
    const b = win.getBounds();
    const inside = point.x >= b.x && point.x < b.x + b.width &&
                   point.y >= b.y && point.y < b.y + b.height;
    if (!inside) {
      if (cursorInside) {                      // 刚离开窗口：立刻恢复穿透
        cursorInside = false;
        if (forcePassthrough) {
          // 锁开着：光标离开窗口 → 小锁例外失效，窗口回到强制穿透
          lockHover = false;
          try { win.webContents.send('passthrough:lock-hover', false); } catch { /* ignore */ }
          try { win.setIgnoreMouseEvents(true, { forward: true }); } catch { /* ignore */ }
        } else if (!draggingWin && !uiLock) {
          win.setIgnoreMouseEvents(true, { forward: true });
          // 回声给页面：否则页面里的 ignoring 还停在 false，
          // 用户下一次点"切换穿透"会被"状态没变"短路，要连点两下才生效
          try { win.webContents.send('passthrough:state', true); } catch { /* ignore */ }
        }
      }
      return;
    }
    cursorInside = true;
    try {
      win.webContents.send('win:cursor', Math.round(point.x - b.x), Math.round(point.y - b.y));
    } catch (_) { /* 页面还没就绪，下一轮再说 */ }
  }, 40);
}

function stopCursorProbe() {
  if (cursorTimer) { clearInterval(cursorTimer); cursorTimer = null; }
}

// --------------------------------------------------------------------------- //
// 右键拖拽：页面只报屏幕坐标，移动窗口这件事交给主进程
//   - 穿透模式下 -webkit-app-region: drag 会和 setIgnoreMouseEvents 打架（一拖就断），
//     所以不用原生拖拽区，改成自己算偏移量调 win.setPosition
//   - 拖拽开始时强制关穿透，否则中途一旦被改回穿透，鼠标事件链断掉、拖拽就停住
// --------------------------------------------------------------------------- //
let dragOrigin = null;   // { x, y, sx, sy}：窗口初始位置 + 按下时的屏幕坐标
let draggingWin = false; // 拖拽期间禁止任何"打开穿透"的请求

ipcMain.on('win:drag-start', (_evt, pos) => {
  if (!win || win.isDestroyed() || manualPassthrough || forcePassthrough) return;
  draggingWin = true;
  win.setIgnoreMouseEvents(false, { forward: true });
  if (win.isMinimized()) win.restore();
  win.focus();
  if (typeof win.moveTop === 'function') win.moveTop();
  if (largeMode) {
    // 放大态只允许前端移动模型，锁定覆盖窗口本身。
    dragOrigin = null;
    win.webContents.send('pet:cry', true);
    return;
  }
  const [x, y] = win.getPosition();
  dragOrigin = {
    x,
    y,
    sx: (pos && pos.screenX) || 0,
    sy: (pos && pos.screenY) || 0,
  };
  // 拖拽期间绝不允许穿透；焦点确保 mousemove 不会中断。
  // 主进程亲自广播"正在拖"，页面不依赖 DOM 事件（失焦/系统拖拽会吃掉 pointer 事件）
  win.webContents.send('pet:cry', true);
});

ipcMain.on('win:drag-move', (_evt, pos) => {
  if (!win || win.isDestroyed() || largeMode || !dragOrigin || !pos) return;
  const x = Math.round(dragOrigin.x + (pos.screenX - dragOrigin.sx));
  const y = Math.round(dragOrigin.y + (pos.screenY - dragOrigin.sy));
  win.setPosition(x, y, false);             // false = 不做动画，跟手
});

ipcMain.on('win:drag-end', () => {
  dragOrigin = null;
  draggingWin = false;
  if (win && !win.isDestroyed()) win.webContents.send('pet:cry', false);
});

/* 左上角图标拖拽：即使在大模式锁定时也允许拖动窗口
   页面在图标上 mousedown 后发送 win:drag-from-icon-start，
   随后 mousemove 发送 win:drag-from-icon-move，
   mouseup 发送 win:drag-from-icon-end */
let iconDragOrigin = null;

ipcMain.on('win:drag-from-icon-start', (_evt, pos) => {
  if (!win || win.isDestroyed() || !pos) return;
  try {
    // 即使在 largeMode 下也允许通过图标拖拽
    iconDragOrigin = {
      x: win.getBounds().x,
      y: win.getBounds().y,
      sx: Math.round(pos.screenX) || 0,
      sy: Math.round(pos.screenY) || 0,
    };
    // 拖拽期间强制关闭穿透，防止中断
    win.setIgnoreMouseEvents(false, { forward: true });
    if (win.isMinimized()) win.restore();
    win.focus();
    if (typeof win.moveTop === 'function') win.moveTop();
    win.webContents.send('pet:cry', true);
  } catch (err) {
    console.error('[window] win:drag-from-icon-start 异常:', err && err.message);
    iconDragOrigin = null;
  }
});

ipcMain.on('win:drag-from-icon-move', (_evt, pos) => {
  if (!win || win.isDestroyed() || !iconDragOrigin || !pos) return;
  try {
    const x = Math.round(iconDragOrigin.x + (pos.screenX - iconDragOrigin.sx));
    const y = Math.round(iconDragOrigin.y + (pos.screenY - iconDragOrigin.sy));

    // 限制在屏幕工作区内
    const { workArea } = screen.getDisplayMatching(win.getBounds());
    const bounds = win.getBounds();
    const clampedX = Math.max(workArea.x, Math.min(x, workArea.x + workArea.width - bounds.width));
    const clampedY = Math.max(workArea.y, Math.min(y, workArea.y + workArea.height - bounds.height));

    safeSetBounds({ x: clampedX, y: clampedY, width: bounds.width, height: bounds.height });
  } catch (err) {
    console.error('[window] win:drag-from-icon-move 异常:', err && err.message);
  }
});

ipcMain.on('win:drag-from-icon-end', () => {
  iconDragOrigin = null;
  if (win && !win.isDestroyed()) win.webContents.send('pet:cry', false);
});

ipcMain.on('win:large-mode', (_evt, on) => {
  if (!win || win.isDestroyed()) return;
  try {
    const enable = !!on;
    if (enable === largeMode) return;

    if (enable) {
      // 进入全屏锁定模式
      normalWindowBounds = win.getBounds();
      largeMode = true;
      const { workArea } = screen.getDisplayMatching(normalWindowBounds);
      // 使用 safeSetBounds 确保安全
      safeSetBounds({ x: workArea.x, y: workArea.y, width: workArea.width, height: workArea.height });
      // 进入全屏模式时强制禁用鼠标穿透，确保可交互
      win.setIgnoreMouseEvents(false, { forward: true });
      console.log('[window] 进入全屏锁定模式');
    } else {
      // 退出全屏锁定模式
      largeMode = false;
      const wa = screen.getDisplayMatching(win.getBounds()).workArea;
      const b = normalWindowBounds || { x: wa.x, y: wa.y, width: 460, height: 800 };
      const width = Math.min(b.width, wa.width);
      const height = Math.min(b.height, wa.height);
      const x = Math.max(wa.x, Math.min(b.x, wa.x + wa.width - width));
      const y = Math.max(wa.y, Math.min(b.y, wa.y + wa.height - height));
      safeSetBounds({ x, y, width, height });
      normalWindowBounds = null;
      console.log('[window] 退出全屏锁定模式');
    }
    // 通知页面同步 UI 状态（显示/隐藏 pet-full、pet-zoom-large 等）
    win.webContents.send('win:large-mode', largeMode);
  } catch (err) {
    console.error('[window] win:large-mode 异常:', err && err.message);
  }
});

ipcMain.on('win:quit', () => quitApp());

ipcMain.on('win:hide', () => win && win.hide());

ipcMain.on('win:always-on-top', (_evt, on) => {
  if (!win) return;
  win.setAlwaysOnTop(!!on);
  win.webContents.send('always-on-top:state', !!on);
});

// 一键变身时页面请求换窗口高度（大鲸鱼更占地方）。
// 只改高度、不动宽度，窗口贴着屏幕底边往上长，这样桌宠看着还站在原位。
// 面板里的"打开官网下载"之类：只放行 http(s)，剩下的交给系统默认浏览器
ipcMain.on('shell:open-external', (_evt, url) => {
  const text = String(url || '');
  if (/^https?:\/\//i.test(text) && text.length < 2048) {
    shell.openExternal(text).catch(() => {});
  }
});

ipcMain.on('win:toggle-visible', () => {
  if (!win) return;
  win.isVisible() ? win.hide() : win.show();
});

ipcMain.on('backend:restart', async () => {
  const res = await restartBackend();
  if (win) win.webContents.send('backend:restarted', !!res.ok);
});

ipcMain.on('win:set-height', (_evt, want) => {
  if (!win || win.isDestroyed()) return;
  // 全屏透明覆盖模式下窗口尺寸固定 = 工作区，不再按模型大小撑高（撑了就破坏全屏）
  if (!process.env.PET_WINDOWED) return;
  try {
    const { workArea } = screen.getPrimaryDisplay();
    const [w, h] = win.getSize();
    const bottom = win.getPosition()[1] + h;
    const target = Math.max(600, Math.min(Math.round(Number(want)) || h, workArea.height));
    if (Math.abs(target - h) < 2) return;
    const y = Math.max(workArea.y, Math.min(bottom - target, workArea.y + workArea.height - target));
    safeSetBounds({ x: win.getBounds().x, y: Math.round(y), width: w, height: target });
  } catch (err) {
    console.error('[window] win:set-height 异常:', err && err.message);
  }
});

/* 方案 B：滚轮把模型放大到超出窗口时，页面报"需要多大"，这里把窗口撑开。
   规则：
   - 只夹到当前显示器的工作区（不能顶到屏幕外）
   - 以窗口中心为基点向四周撑，模型在屏幕上的位置不跳
   - 窗口是无边框透明窗，getBounds 的宽高就是内容尺寸
   - 严格的 NaN/边界防护，防止 0x80000003 崩溃 */
function safeSetBounds(bounds) {
  if (!win || win.isDestroyed()) return false;
  try {
    const { x, y, width, height } = bounds;
    // NaN/Infinity/非数值防护
    if (!Number.isFinite(x) || !Number.isFinite(y) || !Number.isFinite(width) || !Number.isFinite(height)) {
      console.error('[window] safeSetBounds: 非法数值', bounds);
      return false;
    }
    // 尺寸下限防护
    const safeW = Math.max(200, Math.floor(width));
    const safeH = Math.max(200, Math.floor(height));
    // 坐标取整
    const safeX = Math.floor(x);
    const safeY = Math.floor(y);
    win.setBounds({ x: safeX, y: safeY, width: safeW, height: safeH }, false);
    return true;
  } catch (err) {
    console.error('[window] safeSetBounds 失败:', err && err.message);
    return false;
  }
}

ipcMain.on('win:content-size', (_evt, size) => {
  if (!win || win.isDestroyed() || !size) return;
  try {
    const cur = win.getBounds();
    const { workArea } = screen.getDisplayMatching(cur);

    // 严格的数值校验
    const wantW = Math.round(Number(size.width)) || cur.width;
    const wantH = Math.round(Number(size.height)) || cur.height;
    if (!Number.isFinite(wantW) || !Number.isFinite(wantH)) {
      console.warn('[window] win:content-size 收到非法尺寸:', size);
      return;
    }

    const targetW = Math.max(320, Math.min(wantW, workArea.width));
    const targetH = Math.max(360, Math.min(wantH, workArea.height));
    if (Math.abs(targetW - cur.width) < 2 && Math.abs(targetH - cur.height) < 2) return;

    let x = Math.round(cur.x - (targetW - cur.width) / 2);
    let y = Math.round(cur.y - (targetH - cur.height) / 2);
    x = Math.max(workArea.x, Math.min(x, workArea.x + workArea.width - targetW));
    y = Math.max(workArea.y, Math.min(y, workArea.y + workArea.height - targetH));

    safeSetBounds({ x, y, width: targetW, height: targetH });
    console.log('[window] 内容尺寸 →', targetW + 'x' + targetH);
  } catch (err) {
    console.error('[window] win:content-size 异常:', err && err.message);
  }
});

// --------------------------------------------------------------------------- //
// 生命周期
// --------------------------------------------------------------------------- //

// 开发/自动化测试用：允许指定独立 userData 目录，
// 否则第二个实例会因为单实例锁直接退出，没法在旁边开一个"测试副本"。
if (process.env.PET_USER_DATA_DIR) {
  try { app.setPath('userData', process.env.PET_USER_DATA_DIR); } catch { /* ignore */ }
}

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (win) { win.show(); win.focus(); }
  });

  app.whenReady().then(async () => {
    createWindow();
    createTray();
    startCursorProbe();          // 解穿透死锁：主进程轮询光标 → 页面判命中
    await loadApp();

    // Ctrl+Alt+Q 退出（无边框窗口没有关闭按钮，必须留一个不依赖鼠标的退路）
    const { globalShortcut } = require('electron');
    globalShortcut.register('Control+Alt+Q', () => quitApp());
    globalShortcut.register('Control+Alt+D', () => {
      if (win) win.webContents.toggleDevTools();
    });
    // CommandOrControl+Alt+M = 强制关闭穿透（穿透开着时点不到窗口，这是键盘逃生通道）
    globalShortcut.register('CommandOrControl+Alt+M', () => {
      console.log('[shortcut] 强制关闭鼠标穿透');
      setForcePassthrough(false);           // 连"手动穿透锁"一起解掉
      setPassthrough(false);
    });
    // CommandOrControl+Alt+N = 重新打开穿透
    globalShortcut.register('CommandOrControl+Alt+N', () => setPassthrough(true));
    // Ctrl+Shift+P = 手动穿透锁的开关（开着的时候窗口点不到，只能靠它 / 托盘救回来）
    globalShortcut.register('Control+Shift+P', () => {
      console.log('[shortcut] 切换手动穿透锁');
      toggleForcePassthrough();
    });
    // Ctrl+Alt+R = 重新加载页面（改了 index.html 之后不用重启 exe，按一下就生效）
    globalShortcut.register('Control+Alt+R', () => {
      if (win) {
        console.log('[shortcut] 重新加载页面');
        win.reload();
      }
    });

    app.on('activate', () => {
      if (BrowserWindow.getAllWindows().length === 0) {
        createWindow();
        loadApp();
      }
    });
  });

  app.on('window-all-closed', () => {
    // 桌宠不该"关窗口就退"，交给托盘
    if (process.platform !== 'darwin' && quitting) app.quit();
  });

  app.on('will-quit', () => {
    const { globalShortcut } = require('electron');
    globalShortcut.unregisterAll();
    stopCursorProbe();
    if (frontendServer) { try { frontendServer.close(); } catch { /* ignore */ } frontendServer = null; }
    stopBackend();
  });
}
