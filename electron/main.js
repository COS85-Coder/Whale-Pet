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

const { app, BrowserWindow, Tray, Menu, ipcMain, nativeImage, screen, shell, globalShortcut } = require('electron');
const path = require('node:path');
const http = require('node:http');
const { spawn, spawnSync } = require('node:child_process');
const PET_CONFIG = require('./passthrough-config.js');
const { createPassthroughMachine, STATE } = require('./passthrough-state.js');
const { createRectRegistry } = require('./passthrough-rects.js');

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
let rendererAlive = true;   // 渲染进程是否还活着（false 时不要再往页面 send）
let tray = null;
let backendChild = null;     // 只有我们自己拉起来的才负责关掉
/* spawn 出来到"认领"之间还有 1.2 秒空窗（见 spawnBundledBackend / spawnBackendWith 的
   setTimeout），这期间 backendChild 还是 null。若此时退出，进程就漏了 —— 所以 spawn
   成功立刻进这个集合，认领或失败时再移出。集合里的都是我们自己拉起来的。 */
const pendingBackends = new Set();
let frontendServer = null;
let frontendUrl = '';

/* 走动只对像素皮肤有效：菜单据此把「让她走走」置灰并改文案（Live2D 不做任何位移） */
function isPixelSkin() {
  return currentSkin === SKIN_SPRITE;
}
function walkMenuLabel() {
  return isPixelSkin() ? '🚶 让她走走' : '🚶 让她走走（仅像素皮肤可用）';
}

// --------------------------------------------------------------------------- //
// 皮肤（托盘一键切换）
//   sprite = Q版像素皮（URL 带 ?pixel），live2d = 大鲸鱼（URL 去掉 ?pixel）。
//   切换 = 重载当前窗口 URL，重载前后把窗口 x/y/width/height 原样放回去，
//   不重启程序、不动走动/气泡/摸部位/状态条的任何逻辑。
//   选择写进 .env 的 UI_SKIN（由 /api/settings/ui 落盘）；启动优先级：
//   PET_PIXEL 环境变量 > UI_SKIN > 默认 live2d。环境变量在时菜单两项置灰。
// --------------------------------------------------------------------------- //

const SKIN_SPRITE = 'sprite';
const SKIN_LIVE2D = 'live2d';
const SKIN_ENV_LOCKED = !!process.env.PET_PIXEL;   // 环境变量优先，且锁死菜单
let currentSkin = SKIN_LIVE2D;
let skinSwitching = false;
let suppressHeightUntil = 0;   // 切换后的一小段时间内压掉页面请求改窗口高度

function skinLabel(skin) {
  return skin === SKIN_SPRITE ? 'Q版' : 'Live2D';
}

function envFilePath() {
  const custom = (process.env.PET_ENV_FILE || '').trim();
  return custom || path.join(PROJECT_ROOT, '.env');
}

/** 读 .env 里的 UI_SKIN；没写 / 写坏都回落 live2d。读不到不算错。 */
function readEnvSkin() {
  try {
    const fs = require('node:fs');
    const file = envFilePath();
    if (!fs.existsSync(file)) return SKIN_LIVE2D;
    for (const line of fs.readFileSync(file, 'utf8').split(/\r?\n/)) {
      const m = /^\s*UI_SKIN\s*=\s*(.*)$/.exec(line);
      if (m) {
        const value = m[1].trim().replace(/^["']|["']$/g, '').toLowerCase();
        return value === SKIN_SPRITE ? SKIN_SPRITE : SKIN_LIVE2D;
      }
    }
  } catch (err) {
    console.warn('[skin] 读 UI_SKIN 失败，按 live2d 处理：', err && err.message);
  }
  return SKIN_LIVE2D;
}

/** 启动时定一次皮肤（必须在拼前端 URL、建托盘之前调）。 */
function resolveSkinAtBoot() {
  currentSkin = SKIN_ENV_LOCKED ? SKIN_SPRITE : readEnvSkin();
  console.log(
    '[skin] 启动皮肤 =', skinLabel(currentSkin),
    SKIN_ENV_LOCKED ? '(环境变量 PET_PIXEL 指定，菜单置灰)' : `(来自 ${envFilePath()} 的 UI_SKIN)`
  );
  return currentSkin;
}

/** 当前皮肤对应的页面 URL：sprite 带 pixel 参数，live2d 去掉。 */
function urlForSkin(skin) {
  const base = frontendUrl || `${BASE_URL}/`;
  try {
    const url = new URL(base);
    if (skin === SKIN_SPRITE) url.searchParams.set('pixel', '1');
    else url.searchParams.delete('pixel');
    return url.toString();
  } catch (err) {
    console.warn('[skin] URL 解析失败：', err && err.message);
    return base;
  }
}

/** 极简 JSON POST（只用来写 /api/settings/ui），永不 reject。 */
function postJson(pathname, payload, timeoutMs = 4000) {
  return new Promise((resolve) => {
    try {
      const data = Buffer.from(JSON.stringify(payload || {}));
      const req = http.request(
        {
          host: HOST,
          port: PORT,
          path: pathname,
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'Content-Length': data.length },
          timeout: timeoutMs,
        },
        (res) => {
          let body = '';
          res.on('data', (chunk) => { body += chunk; });
          res.on('end', () => {
            try { resolve(JSON.parse(body)); } catch { resolve({ ok: res.statusCode === 200, raw: body }); }
          });
        }
      );
      req.on('timeout', () => { req.destroy(); resolve({ ok: false, error: 'timeout' }); });
      req.on('error', (err) => resolve({ ok: false, error: err.message }));
      req.write(data);
      req.end();
    } catch (err) {
      resolve({ ok: false, error: err && err.message });
    }
  });
}

/** 切换提示：优先托盘气泡，托盘不可用就只留日志（不影响切换本身）。 */
function skinToast(text) {
  console.log('[skin] 提示：', text);
  try {
    if (tray && !tray.isDestroyed()) {
      tray.setToolTip(`鲸娘 · ${text}`);
      tray.displayBalloon({ title: '鲸娘', content: text, iconType: 'info', noSound: true });
    }
  } catch (err) {
    console.warn('[skin] 托盘气泡不可用：', err && err.message);
  }
}

function buildSkinSubmenu() {
  const locked = SKIN_ENV_LOCKED;
  const items = [
    {
      label: 'Q版（Sprite）',
      type: 'radio',
      checked: currentSkin === SKIN_SPRITE,
      enabled: !locked && !skinSwitching,
      click: () => { applySkin(SKIN_SPRITE); },
    },
    {
      label: 'Live2D',
      type: 'radio',
      checked: currentSkin === SKIN_LIVE2D,
      enabled: !locked && !skinSwitching,
      click: () => { applySkin(SKIN_LIVE2D); },
    },
  ];
  if (locked) {
    items.push(
      { type: 'separator' },
      { label: '当前由环境变量 PET_PIXEL 指定', enabled: false }
    );
  }
  return { label: '🎨 皮肤', submenu: items };
}

/**
 * 切皮肤：记 rect → 落盘设置 → 重载 URL → 把 rect 放回去。
 * try/finally 保证 busy 一定复位；任何一步失败都停留在"上一套可用状态"。
 */
async function applySkin(next) {
  if (next !== SKIN_SPRITE && next !== SKIN_LIVE2D) return;
  if (SKIN_ENV_LOCKED) {
    console.warn('[skin] 环境变量 PET_PIXEL 生效中，忽略切换请求');
    return;
  }
  if (skinSwitching) {
    console.warn('[skin] 上一次切换还没结束，忽略本次请求');
    return;
  }
  if (next === currentSkin) return;

  skinSwitching = true;
  refreshTrayMenu();                       // 立刻反映"切换中"（菜单项暂灰）
  const startedAt = Date.now();
  const from = currentSkin;
  try {
    const before = win && !win.isDestroyed() ? win.getBounds() : null;
    skinToast(`正在切换到${skinLabel(next)}…`);

    const saved = await postJson('/api/settings/ui', { skin: next });
    if (!saved || saved.ok !== true) {
      console.warn('[skin] 写入设置失败（不影响本次切换）：', saved && (saved.error || saved.raw));
    }

    currentSkin = next;
    const target = urlForSkin(next);
    frontendUrl = target;                  // 之后重启后端等路径重载也用这套皮肤

    if (win && !win.isDestroyed()) {
      suppressHeightUntil = Date.now() + 3000;
      await new Promise((resolve) => {
        let settled = false;
        const settle = () => { if (settled) return; settled = true; clearTimeout(timer); resolve(); };
        const timer = setTimeout(settle, 15000);
        win.webContents.once('did-finish-load', settle);
        win.loadURL(target).catch((err) => {
          console.warn('[skin] 页面重载失败：', err && err.message);
          settle();
        });
      });
      suppressHeightUntil = Date.now() + 3000;
      if (before) safeSetBounds(before);   // 位置/尺寸原样放回
      if (!win.isVisible()) win.show();
    }

    const after = win && !win.isDestroyed() ? win.getBounds() : null;
    console.log(
      `[skin] ${skinLabel(from)} → ${skinLabel(next)} 完成：url=${target}` +
      ` rect=${after ? `${after.x},${after.y},${after.width}x${after.height}` : 'n/a'}` +
      ` 耗时=${Date.now() - startedAt}ms`
    );
    skinToast(`已切换到${skinLabel(next)}`);
  } catch (err) {
    console.error('[skin] 切换失败，保持原皮肤：', err && err.message);
    currentSkin = from;
    skinToast('切换皮肤失败');
  } finally {
    skinSwitching = false;
    suppressHeightUntil = Date.now() + 1500;
    refreshTrayMenu();
  }
}

// 调试入口：只有开了调试端口（PET_DEBUG_PORT）才挂，验收脚本据此走托盘菜单同一条 applySkin。
// 正常运行时 globalThis 上没有这个东西。
if (process.env.PET_DEBUG_PORT) {
  globalThis.__petSkin = {
    apply: (skin) => applySkin(skin),
    state: () => {
      let bounds = null;
      try { bounds = win && !win.isDestroyed() ? win.getBounds() : null; } catch { bounds = null; }
      return { current: currentSkin, label: skinLabel(currentSkin), url: frontendUrl, locked: SKIN_ENV_LOCKED, busy: skinSwitching, bounds, visible: !!(win && !win.isDestroyed() && win.isVisible()) };
    },
    menu: () => {
      const sub = buildSkinSubmenu();
      return {
        label: sub.label,
        items: sub.submenu.map((it) => ({
          label: it.label, type: it.type || 'normal', enabled: it.enabled !== false, checked: !!it.checked,
        })),
      };
    },
  };
}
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
    pendingBackends.add(child);   // 先记上：1.2 秒空窗里退出也不会漏杀
    let settled = false;
    const fail = (err) => {
      if (settled) return;
      settled = true;
      pendingBackends.delete(child);
      resolve({ ok: false, error: String(err) });
    };
    child.on('error', fail);
    child.on('exit', (code) => {
      pendingBackends.delete(child);   // 自己退了就不用再管
      if (code !== 0 && code !== null) fail(`内置后端退出，code=${code}`);
    });
    setTimeout(() => {
      if (settled) return;
      settled = true;
      pendingBackends.delete(child);   // 已认领，交给 backendChild 管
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
    pendingBackends.add(child);   // 先记上：1.2 秒空窗里退出也不会漏杀
    let settled = false;
    const fail = (err) => {
      if (settled) return;
      settled = true;
      pendingBackends.delete(child);
      resolve({ ok: false, error: String(err) });
    };
    child.on('error', fail);        // 比如没装 python，这里会 ENOENT
    child.on('exit', (code) => {
      pendingBackends.delete(child);   // 自己退了就不用再管
      if (code !== 0 && code !== null) fail(`后端进程退出，code=${code}`);
    });
    // spawn 成功与否要等一下才知道（ENOENT 是异步的）
    setTimeout(() => {
      if (settled) return;
      settled = true;
      pendingBackends.delete(child);   // 已认领，交给 backendChild 管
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
  // 正在退出就别再拉新的：否则 stopBackend() 刚杀完，这里又把后端拉回来
  if (quitting || quitOnce) return { ok: false, spawned: false };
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
      try { killPid(res.child.pid, '启动未就绪的后端'); } catch { /* ignore */ }
      pendingBackends.delete(res.child);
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
    try { killPid(res.child.pid, '启动未就绪的后端'); } catch { /* ignore */ }
      pendingBackends.delete(res.child);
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
    if (quitting || quitOnce) return;   // 正在退出，别再重试拉起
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
      /* 开发模式标记：只有非打包运行才带 ?dev=1。
         打包版（app.isPackaged === true）地址里没有这个参数，
         页面据此不挂 petDebugHunger 之类的调试入口。 */
      const devSuffix = app.isPackaged ? '' : '?dev=1';
      /* 像素分支入口：窗口是无边框的，没法手打 ?pixel，
         所以像素皮肤（环境变量 PET_PIXEL，或设置里 ui.skin = sprite）时拼上 pixel 参数。
         Live2D 时拼出来的 URL 和以前完全一样。 */
      const pixelSuffix = currentSkin === SKIN_SPRITE ? (devSuffix ? '&pixel=1' : '?pixel=1') : '';
      frontendUrl = `http://${HOST}:${address.port}/${devSuffix}${pixelSuffix}`;
      console.log('[frontend] 本地页面服务就绪：', frontendUrl, devSuffix ? '(dev)' : '(prod)');
      resolve(frontendUrl);
    });
  });
}

/**
 * 关掉我们自己拉起来的后端。
 *   · Windows 上用 taskkill /PID <pid> /T /F 整棵树杀 —— PyInstaller 打出来的
 *     pet-backend.exe 是"引导器 + 真正的服务进程"两层，child.kill() 只做
 *     TerminateProcess 打掉引导器，服务进程会漏下来继续占着 8080。
 *   · pendingBackends 里是刚 spawn、还没被认领（1.2 秒空窗期）的子进程，一起杀。
 *   · backendChild 和 pendingBackends 都空 → 说明后端是外部已在跑的，一根手指都不碰。
 */
function stopBackend() {
  const targets = [];
  if (backendChild && backendChild.pid) targets.push([backendChild.pid, '我们拉起的后端']);
  for (const child of pendingBackends) {
    if (child && child.pid) targets.push([child.pid, '刚拉起、尚未认领的后端']);
  }
  if (!targets.length) return;          // 外部后端：不杀

  for (const [pid, why] of targets) killPid(pid, why);
  backendChild = null;
  pendingBackends.clear();
}

/* 退出路径统一入口：before-quit / will-quit / session-end / quitApp 都会调，
   用 quitOnce 防重入，避免同一个 pid 被 taskkill 打好几遍。 */
let quitOnce = false;
function stopBackendForQuit() {
  if (quitOnce) return;
  // 没有我们拉起的后端就什么都不做，也不上锁 —— 否则"根本没后端时的一次退出尝试"
  // 会把锁留住，之后真正退出反而被杀软逻辑跳过（ready 之前调 app.quit() 不生效就会踩到）。
  if (!backendChild && pendingBackends.size === 0) return;
  quitOnce = true;
  stopBackend();
  // 退出若被打断（进程还活着），3 秒后解锁，保证下一次退出照样能杀
  const unlock = setTimeout(() => { quitOnce = false; }, 3000);
  if (unlock.unref) unlock.unref();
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
      // /T = 连子进程一起，/F = 强制。PyInstaller 的引导器/服务进程必须整棵树打掉
      const r = spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], { windowsHide: true, encoding: 'utf8' });
      if (r.status === 0) {
        console.log(`[backend] 已结束 pid ${pid}（${why}）`);
      } else {
        const detail = ((r.stderr || '') + (r.stdout || '')).trim() || `taskkill exit=${r.status}`;
        console.log(`[backend] 结束 pid ${pid} 失败（${why}）：`, detail);
      }
      return;
    }
    process.kill(Number(pid), 'SIGTERM');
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
  stopBackend();          // 已含 taskkill /T 树杀 + 空窗期子进程，不用再单独 killPid 一遍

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

// --------------------------------------------------------------------------- //
// 鼠标穿透：多矩形 + 180ms 滞回（事件驱动 + 心跳，不再轮询光标）               //
//   渲染层负责两件事：① 每 100ms 报一次"该可点的矩形列表"（心跳）             //
//                     ② 光标一动就报坐标                                    //
//   要不要真的穿透、什么时候反悔，全部由状态机一处决定（passthrough-state.js）。//
//   矩形判定由 passthrough-rects.js 负责；渲染层心跳超时 → 'stale' hold 强制穿透。
// --------------------------------------------------------------------------- //
let passthroughMachine = null;

function passthrough() {
  if (!passthroughMachine) {
    passthroughMachine = createPassthroughMachine({
      hysteresisMs: PET_CONFIG.HYSTERESIS_MS,
      apply: (ignore) => {
        if (!win || win.isDestroyed()) return;
        try {
          win.setIgnoreMouseEvents(!!ignore, { forward: true });
        } catch (err) {
          console.error('[passthrough] setIgnoreMouseEvents 失败：', err && err.message);
        }
      },
      onStateChange: (ignore) => {
        // 回声给页面：preload 用 ignoring 判断"现在能不能开始拖窗口"
        if (!win || win.isDestroyed()) return;
        // 渲染进程已经死了还去 send 的话，Electron 会在内部抛
        // "Render frame was disposed..."（catch 不住，只会刷屏）。心跳看门狗正好会
        // 在渲染层刚崩时触发一次状态切换，所以这里必须先看渲染进程是否还活着。
        if (!rendererAlive || win.webContents.isDestroyed()) {
          console.log('[passthrough] ->', ignore ? '穿透' : '可点', '(渲染进程已退出，跳过回声)');
          return;
        }
        try { win.webContents.send('passthrough:state', !!ignore); } catch { /* ignore */ }
        console.log('[passthrough] ->', ignore ? '穿透' : '可点');
      },
    });
  }
  return passthroughMachine;
}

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
  // forward: true 让页面仍能收到 mousemove —— 事件驱动方案全靠它：
  // 穿透状态下页面收不到普通鼠标事件，但能收到转发过来的 mousemove，
  // preload 就是靠这个判断"光标进/出命中盒"，再让状态机决定要不要解除穿透。
  win.setIgnoreMouseEvents(true, { forward: true });
  win.setAlwaysOnTop(true, 'screen-saver');
  win.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });

  // 右键菜单由主进程弹（渲染层那套自己画的菜单已经删掉了，见 preload.js）
  bindContextMenu();

  // 命中盒参数以主进程为准（preload 里有同值兜底：sandbox 下它 require 不到本文件）。
  // 用 on 而不是 once：后端重启会 reload 页面，重载后还得再发一次。
  win.webContents.on('did-finish-load', () => {
    try {
      win.webContents.send('pet:config', {
        hitbox: PET_CONFIG.HITBOX,
        extraSelectors: PET_CONFIG.EXTRA_SELECTORS,
        hitboxId: PET_CONFIG.HITBOX_ID,
        interactiveClass: PET_CONFIG.INTERACTIVE_CLASS,
        heartbeatMs: PET_CONFIG.RECT_HEARTBEAT_MS,
      });
    } catch { /* ignore */ }
  });

  win.once('ready-to-show', () => win.show());
  // 渲染进程存活标记：心跳超时 / 崩溃后不要往一个死掉的 frame 里 send
  win.webContents.on('render-process-gone', () => {
    rendererAlive = false;
    console.log('[window] 渲染进程已退出，暂停向页面推送状态');
  });
  win.webContents.on('did-finish-load', () => { rendererAlive = true; });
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
      label: walkMenuLabel(),
      enabled: isPixelSkin(),
      click: () => {
        if (!win || !isPixelSkin()) return;
        if (!win.isVisible()) win.show();
        setForcePassthrough(false);
        setPassthrough(false);
        win.webContents.send('pet:walk');
      },
    },
    buildSkinSubmenu(),
    {
      // 游戏模式：只留角色和气泡，控件全藏；ESC 也能退（页面里接的）
      label: '🎮 游戏模式',
      type: 'checkbox',
      checked: gameMode,
      click: (item) => setGameMode(item.checked),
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
  if (!win || win.isDestroyed()) return;
  if (forcePassthrough) return;             // 手动穿透锁定期间，别的路径不许改窗口穿透
  if (draggingWin && ignore) return;        // 拖拽窗口期间不允许被改回穿透
  // 一次性"推一把"：立刻切成指定状态，保持 1.2s 后交回自动判定（命中盒 + 滞回）。
  // 快捷键 Ctrl+Alt+M / N、托盘的「打开设置面板 / 喂饭」都走这里 ——
  // 它们的本意是"临时让窗口能吃鼠标"，不是长期钉住状态。
  passthrough().holdFor('nudge', ignore ? STATE.IGNORING : STATE.INTERACTIVE, 1200);
}

function quitApp() {
  quitting = true;
  stopBackendForQuit();   // 与 before-quit / will-quit / session-end 共用防重入
  app.quit();
}

// --------------------------------------------------------------------------- //
// IPC
// --------------------------------------------------------------------------- //

// 渲染层上报两件事：
//   ① pet:rects   —— "现在该可点的所有矩形"（每 RECT_HEARTBEAT_MS 一次，兼作心跳）
//   ② pet:pointer —— 光标坐标（mousemove 节流 + mouseleave 时立即报）
// 判定只在主进程做：光标落在任一矩形里 → 可点；否则穿透（离开后走 180ms 滞回）。
const rectRegistry = createRectRegistry({ staleMs: PET_CONFIG.RECT_STALE_MS });
let lastPointer = { x: -1, y: -1 };
let rectsStale = false;

function applyPointer(x, y) {
  lastPointer = { x, y };
  if (!win || win.isDestroyed()) return;
  if (rectsStale) return;                      // 渲染层失联：保持穿透，别信任何旧坐标
  if (rectRegistry.contains(x, y)) passthrough().enter();
  else passthrough().leave();
}

// 心跳看门狗：只在"失联 / 恢复"那一刻改一次窗口，不是每帧都动。
// 渲染层被杀掉后 500ms 内窗口必须自己放回穿透，否则一个画不出界面的窗口会挡住整块桌面。
function syncRectsStale() {
  const stale = rectRegistry.isStale(Date.now());
  if (stale === rectsStale) return;
  rectsStale = stale;
  console.log('[passthrough] 渲染层心跳', stale ? '超时 → 强制穿透' : '恢复');
  passthrough().setHold('stale', stale ? STATE.IGNORING : null);
}

ipcMain.on('pet:rects', (_evt, list) => {
  rectRegistry.setRects(list);
  syncRectsStale();
  // 矩形变了（聊天面板开/关、窗口尺寸变化）而光标没动，也要按新矩形重判一次
  if (lastPointer.x >= 0 && lastPointer.y >= 0) applyPointer(lastPointer.x, lastPointer.y);
});

ipcMain.on('pet:pointer', (_evt, p) => {
  if (!p) return;
  const x = Number(p.x);
  const y = Number(p.y);
  if (!Number.isFinite(x) || !Number.isFinite(y)) return;
  applyPointer(x, y);
});

setInterval(syncRectsStale, Math.max(50, Math.round(PET_CONFIG.RECT_STALE_MS / 3)));

// --------------------------------------------------------------------------- //
// 触摸互动热区心跳
//   页面每 100ms 上报当前六个热区（head/ear×2/face/hand×2/body/foot 的屏幕矩形）。
//   主进程 500ms 收不到 → 无条件恢复穿透：渲染层崩掉时不能让透明窗把桌面锁死。
//   与上面的 pet:rects 是两条独立通道，任一条超时都强制穿透（双保险）。
// --------------------------------------------------------------------------- //
const HOTZONE_STALE_MS = 500;
let hotZoneSeen = false;
let hotZoneAt = 0;
let hotZones = [];
let hotZoneStale = false;

function syncHotZoneStale() {
  if (!hotZoneSeen) return;                     // 一次都没上报过（功能关着）就别乱锁
  const stale = Date.now() - hotZoneAt > HOTZONE_STALE_MS;
  if (stale === hotZoneStale) return;
  hotZoneStale = stale;
  console.log('[touch] 热区心跳', stale ? '500ms 超时 → 强制穿透' : '恢复');
  passthrough().setHold('touchstale', stale ? STATE.IGNORING : null);
}

ipcMain.on('pet:hotzones', (_evt, list) => {
  hotZones = Array.isArray(list) ? list : [];
  hotZoneAt = Date.now();
  hotZoneSeen = true;
  syncHotZoneStale();
});

setInterval(syncHotZoneStale, 150);

// 渲染层收到 mouseleave 时来问一次"光标到底在哪"。
// 为什么不能直接信 mouseleave：每次 setIgnoreMouseEvents 切换，Chromium 都会补发一条
// 假的 mouseleave（指针并没有真的离开窗口），直接当结论用就会 可点↔穿透 无限自激。
// 这里只回一次真实坐标（屏幕坐标 → 窗口内容区 CSS 坐标），仍然是事件驱动，不是轮询。
ipcMain.handle('pet:cursor', () => {
  if (!win || win.isDestroyed()) return null;
  try {
    const p = screen.getCursorScreenPoint();
    const b = win.getContentBounds();
    const z = win.webContents.getZoomFactor() || 1;
    return { x: (p.x - b.x) / z, y: (p.y - b.y) / z };
  } catch (e) {
    return null;
  }
});

// 页面想临时推一把穿透状态（历史 API petDesktop.setPassthrough）：走 nudge，1.2s 后交回
ipcMain.on('win:set-passthrough', (_evt, on) => setPassthrough(!!on));

// 页面说"我现在有面板开着，别让自动判定插手"：true = 锁死可点
ipcMain.on('win:ui-lock', (_evt, on) => {
  uiLock = !!on;
  if (!win || win.isDestroyed()) return;
  passthrough().setHold('ui', uiLock ? STATE.INTERACTIVE : null);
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
    }
    // 所有强制来源都以 hold 的形式交给状态机，优先级见 HOLD_PRIORITY
    const m = passthrough();
    m.setHold('lock', null);
    m.setHold('manual', manualPassthrough ? STATE.INTERACTIVE : null);
    m.setHold('ui', uiLock ? STATE.INTERACTIVE : null);
    m.setHold('drag', null);
    m.setHold('force', forcePassthrough ? STATE.IGNORING : null);
    // 页面必须知道锁开了：它据此决定要不要把 hover 判定发过来
    try { win.webContents.send('passthrough:manual', forcePassthrough); } catch { /* ignore */ }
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
  passthrough().setHold('lock', lockHover ? STATE.INTERACTIVE : null);
  console.log('[passthrough] 小锁例外 ->', lockHover ? '临时可点' : '恢复穿透');
});

function togglePassthrough() {
  if (forcePassthrough) return;          // 强制穿透锁着的时候，别用"可点"档去覆盖它
  manualPassthrough = !manualPassthrough;
  if (win && !win.isDestroyed()) {
    if (manualPassthrough) draggingWin = false;   // 清掉可能残留的拖拽态
    passthrough().setHold('manual', manualPassthrough ? STATE.INTERACTIVE : null);
    win.webContents.send('win:passthrough-state', manualPassthrough);
  }
  console.log('[passthrough] 手动切换 ->', manualPassthrough ? "锁定可点" : "自动");
}

ipcMain.on('win:toggle-passthrough', () => togglePassthrough());

// --------------------------------------------------------------------------- //
// 游戏模式                                                                     //
//   页面只切 body.game-mode（CSS 负责把控件 display:none），主进程这边只做三件事：
//   ① 托盘/右键菜单勾选 → 发 game:mode ② 记住当前值给菜单用
//   ③ 收页面回告的 game:state（ESC 退出、重启恢复都会回告），把勾选对齐。
//   持久化在页面的 localStorage（pet.gameMode），主进程不落盘、不碰任何穿透逻辑。 //
// --------------------------------------------------------------------------- //
let gameMode = false;

function setGameMode(on) {
  gameMode = !!on;
  if (win && !win.isDestroyed()) {
    try { win.webContents.send('game:mode', gameMode); } catch { /* 渲染层还没起来 */ }
  }
  refreshTrayMenu();   // 勾选状态要立刻反映到托盘
  console.log('[game-mode] ->', gameMode ? 'ON（只留角色与气泡）' : 'OFF');
}

// 页面是状态的真相来源：启动恢复、勾选、ESC 退出都会回告到这里
ipcMain.on('game:state', (_evt, on) => {
  const want = !!on;
  if (want === gameMode) return;      // 菜单点下去的回声，不重复处理
  gameMode = want;
  refreshTrayMenu();
  console.log('[game-mode] 渲染层同步 ->', gameMode ? 'ON' : 'OFF');
});

// --------------------------------------------------------------------------- //
// 右键菜单：搬到主进程                                                            //
//   为什么不在渲染层自己画：元素一旦带上 -webkit-app-region: drag，那片区域的    //
//   所有指针事件就会被窗口管理器吞掉，页面根本收不到 contextmenu。               //
//   这里改成 webContents 的 contextmenu 事件 + Menu.popup()，用系统原生菜单，    //
//   位置/阴影/键盘导航都由系统负责，也不用再跟"穿透/不穿透"抢事件。             //
// --------------------------------------------------------------------------- //
function buildContextMenu() {
  return Menu.buildFromTemplate([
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
      label: walkMenuLabel(),
      enabled: isPixelSkin(),
      click: () => {
        if (!win || !isPixelSkin()) return;
        if (!win.isVisible()) win.show();
        setForcePassthrough(false);
        setPassthrough(false);
        win.webContents.send('pet:walk');
      },
    },
    buildSkinSubmenu(),
    {
      // 游戏模式：只留角色和气泡，控件全藏；ESC 也能退（页面里接的）
      label: '🎮 游戏模式',
      type: 'checkbox',
      checked: gameMode,
      click: (item) => setGameMode(item.checked),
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
      label: '🔒 强制鼠标穿透（Ctrl+Shift+P 解除）',
      type: 'checkbox',
      checked: forcePassthrough,
      click: (item) => setForcePassthrough(item.checked),
    },
    {
      label: '🖱️ 锁定窗口可点（自动切换暂停）',
      click: () => togglePassthrough(),
    },
    { type: 'separator' },
    { label: '❌ 退出程序', click: () => quitApp() },
  ]);
}

let contextMenuOpenedAt = 0;

/** 真正弹菜单。两条触发路径共用，250ms 内重复请求只弹一次。 */
function popContextMenu() {
  if (!win || win.isDestroyed()) return;
  const now = Date.now();
  if (now - contextMenuOpenedAt < 250) return;
  contextMenuOpenedAt = now;
  // 菜单弹出期间整窗锁成可点：否则指针稍微一偏就被判成"离开命中盒"，
  // 菜单项第一下点击直接漏到桌面上。
  passthrough().setHold('menu', STATE.INTERACTIVE);
  const menu = buildContextMenu();
  menu.popup({
    window: win,
    callback: () => passthrough().setHold('menu', null),
  });
}

let contextMenuIpcBound = false;

function bindContextMenu() {
  if (!win || win.isDestroyed()) return;
  // 路径一：webContents 的 contextmenu 事件（Chromium 主动请求系统菜单时）
  win.webContents.on('contextmenu', () => popContextMenu());
  // 路径二：渲染层转发的 IPC。页面里没有 -webkit-app-region: drag，指针事件不会被吞，
  // 所以渲染层一定收得到 contextmenu；两条路都接上，哪条能用都能弹，靠时间戳去重。
  if (!contextMenuIpcBound) {
    contextMenuIpcBound = true;
    ipcMain.on('win:show-context-menu', () => popContextMenu());
  }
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
  passthrough().setHold('drag', STATE.INTERACTIVE);   // 拖拽期间绝不允许被打回穿透
  if (win.isMinimized()) win.restore();
  win.focus();
  if (typeof win.moveTop === 'function') win.moveTop();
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
  if (!win || win.isDestroyed() || !dragOrigin || !pos) return;
  const x = Math.round(dragOrigin.x + (pos.screenX - dragOrigin.sx));
  const y = Math.round(dragOrigin.y + (pos.screenY - dragOrigin.sy));
  win.setPosition(x, y, false);             // false = 不做动画，跟手
});

ipcMain.on('win:drag-end', () => {
  dragOrigin = null;
  draggingWin = false;
  passthrough().setHold('drag', null);              // 交回自动判定（滞回生效）
  if (win && !win.isDestroyed()) win.webContents.send('pet:cry', false);
});

/* 左上角图标拖拽：窗口被缩成小条时也能拖动
   页面在图标上 mousedown 后发送 win:drag-from-icon-start，
   随后 mousemove 发送 win:drag-from-icon-move，
   mouseup 发送 win:drag-from-icon-end */
let iconDragOrigin = null;

ipcMain.on('win:drag-from-icon-start', (_evt, pos) => {
  if (!win || win.isDestroyed() || !pos) return;
  try {
    iconDragOrigin = {
      x: win.getBounds().x,
      y: win.getBounds().y,
      sx: Math.round(pos.screenX) || 0,
      sy: Math.round(pos.screenY) || 0,
    };
    // 拖拽期间强制关闭穿透，防止中断
    passthrough().setHold('drag', STATE.INTERACTIVE);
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
  passthrough().setHold('drag', null);
  if (win && !win.isDestroyed()) win.webContents.send('pet:cry', false);
});

ipcMain.on('win:quit', () => quitApp());

ipcMain.on('win:hide', () => win && win.hide());

ipcMain.on('win:always-on-top', (_evt, on) => {
  if (!win) return;
  win.setAlwaysOnTop(!!on);
  // 原来这里还 send('always-on-top:state')，但渲染层从来没有监听者（IPC 审计发现），已删。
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

ipcMain.on('backend:restart', async () => {
  // 页面调完自己弹 toast，从不消费返回值，所以原来那条 backend:restarted 回声已删
  await restartBackend();
});

ipcMain.on('win:set-height', (_evt, want) => {
  if (!win || win.isDestroyed()) return;
  // 刚切完皮肤：页面自己会请求 940 / 800，会跟"切换前后 rect 不变"打架。
  // 这里短暂压掉这条通道（只影响高度，渲染/气泡/走动都不碰）。
  if (Date.now() < suppressHeightUntil) {
    console.log('[skin] 切换后 3s 内忽略页面改高度请求：', want);
    return;
  }
  // 变身大鲸鱼时页面会请求更高的窗口（requestWindowHeight）。
  // 早期这里有一道 `if (!process.env.PET_WINDOWED) return;` 的守卫，
  // 但全工程没有任何地方设置这个变量 —— 等于这条通道永远空转，
  // 变身时窗口不会变高，大鲸鱼被压在小窗口里。守卫已删，改成只做屏幕夹取。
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
    resolveSkinAtBoot();   // 皮肤要在拼前端 URL / 建托盘之前定下来
    createWindow();
    createTray();          // 托盘是穿透死锁之外的唯一退路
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

  /* 退出兜底：四条退出路径（托盘退出 / Ctrl+Alt+Q / 系统注销关机 / 窗口关闭后 app.quit）
     最终都会落到这里，stopBackendForQuit 自带 quitOnce 防重入。 */
  app.on('before-quit', () => {
    quitting = true;              // 让 ensureBackend / 重试循环立刻收手
    stopBackendForQuit();
  });

  // Windows 注销 / 关机：Electron 只在 Windows 上派发 session-end，走不到 will-quit
  app.on('session-end', () => {
    console.log('[app] 系统注销/关机，正在收尾后端');
    stopBackendForQuit();
  });

  app.on('will-quit', () => {
    const { globalShortcut } = require('electron');
    globalShortcut.unregisterAll();
    if (passthroughMachine) { passthroughMachine.destroy(); passthroughMachine = null; }
    if (frontendServer) { try { frontendServer.close(); } catch { /* ignore */ } frontendServer = null; }
    stopBackendForQuit();
  });
}

// --------------------------------------------------------------------------- //
// 语音输入：按 N 说话（录音 → SenseVoice 转写 → 交给页面发聊天）
// --------------------------------------------------------------------------- //

const VOICE_PY = process.env.PET_PYTHON ||
  'D:\\deepseek-harness\\DSH Desktop\\resources\\office-runtime\\primary-runtime\\dependencies\\python\\python.exe';
const VOICE_REC = path.join(PROJECT_ROOT, 'voice_rec.py');
const VOICE_ASR = 'D:\\Plugins\\dsh-watch\\tools\\asr\\asr_once.py';
const VOICE_MODEL = 'D:\\Plugins\\dsh-watch\\bin\\models\\sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17';

let voiceBusy = false;

const VOICE_LOG = path.join(PROJECT_ROOT, 'voice-log.txt');
function voiceLog(line) {
  try {
    const ts = new Date().toISOString().slice(11, 19);
    require('node:fs').appendFileSync(VOICE_LOG, `[${ts}] ${line}\n`);
  } catch { /* 记日志失败不影响主流程 */ }
}

function sendToPage(channel, payload) {
  try {
    if (win && !win.isDestroyed()) win.webContents.send(channel, payload);
  } catch { /* 页面还没好就算了 */ }
}

function runPython(args, timeoutMs) {
  return new Promise((resolve) => {
    let out = '';
    let err = '';
    let child;
    try {
      child = spawn(VOICE_PY, args, { windowsHide: true });
    } catch (e) {
      resolve({ code: -1, out: '', err: String(e && e.message) });
      return;
    }
    const timer = setTimeout(() => {
      try { child.kill(); } catch { /* ignore */ }
      resolve({ code: -2, out, err: err + ' [timeout]' });
    }, timeoutMs);
    child.stdout.on('data', (d) => { out += d.toString('utf8'); });
    child.stderr.on('data', (d) => { err += d.toString('utf8'); });
    child.on('error', (e) => {
      clearTimeout(timer);
      resolve({ code: -1, out, err: String(e && e.message) });
    });
    child.on('close', (code) => {
      clearTimeout(timer);
      resolve({ code, out, err });
    });
  });
}

async function voicePipeline() {
  if (voiceBusy) return;
  voiceBusy = true;
  const tmp = path.join(app.getPath('temp'), `pet-voice-${Date.now()}.wav`);
  try {
    voiceLog('start');
    sendToPage('voice:state', 'recording');
    const rec = await runPython([VOICE_REC, tmp, '10'], 30000);
    voiceLog('rec code=' + rec.code + ' out=' + rec.out.trim() + ' err=' + rec.err.trim().slice(0, 200));
    if (!/^OK/m.test(rec.out)) {
      voiceLog('rec failed -> empty');
      sendToPage('voice:text', '');
      return;
    }
    if (!/spoke=True/.test(rec.out)) {
      voiceLog('no speech -> empty');
      sendToPage('voice:text', '');
      return;
    }
    sendToPage('voice:state', 'thinking');
    const asr = await runPython([VOICE_ASR, VOICE_MODEL, tmp], 90000);
    const lines = String(asr.out || '').split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    let text = lines.length ? lines[lines.length - 1] : '';
    text = text.replace(/^[\s。，、,.]*/.test(text) ? /^[\s。，、,.]*/.exec(text)[0] : '', '');
    voiceLog('asr code=' + asr.code + ' text=' + JSON.stringify(text) + ' err=' + asr.err.trim().slice(0, 200));
    sendToPage('voice:text', text);
  } catch (e) {
    voiceLog('exception ' + String(e && e.message));
    sendToPage('voice:text', '');
  } finally {
    voiceBusy = false;
  }
}

ipcMain.on('voice:listen', () => { voicePipeline(); });

app.whenReady().then(() => {
  try {
    globalShortcut.register('Control+Alt+N', () => { voicePipeline(); });
  } catch (e) {
    console.error('[voice] 注册全局热键失败:', e && e.message);
  }
});
