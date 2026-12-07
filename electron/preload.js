// preload：页面与主进程之间唯一的桥。
// 只做三件事：① 注入命中盒/关闭键/小锁的样式 ② 上报"光标在不在命中盒里" ③ 暴露极少量 ipc
//
// 注意：这里能碰 DOM，但拿不到页面里的变量（contextIsolation 开着），
// 所以不会污染前端逻辑。
//
// 穿透判定（多矩形 + 滞回）：
//   本文件负责两件事 —— ① 把"该可点的区域"量成矩形列表，每 100ms 重发一次（心跳）
//   ② 把光标坐标报给主进程。到底要不要穿透、离开后多久放穿透，由主进程状态机决定。
//   EXTRA_SELECTORS 只作兜底，新控件只要带 .js-interactive 类就自动进列表。

const { contextBridge, ipcRenderer } = require('electron');

// 命中盒兜底参数：与 passthrough-config.js 保持一致。
// sandbox 下的 preload require 不到本地文件，所以留一份同值兜底；
// 主进程加载完页面会用 pet:config 把权威值推过来覆盖。
const HITBOX_FALLBACK = {
  id: 'pet-hitbox',
  widthRatio: 0.70,
  heightRatio: 0.85,
  alignBottom: true,
  alignCenterX: true,
  extraSelectors: ['#pet-icon-dock'],
  interactiveClass: 'js-interactive',
  heartbeatMs: 100,
};

let ignoring = true;              // 主进程回声：窗口当前是否穿透
let modelDragMode = false;        // 全屏透明覆盖：拖拽改成移动模型，不再动窗口
let inputLocked = false;          // 设置面板/菜单打开时：整窗锁死可点（页面控制）
let draggingWindow = false;       // 拖窗口期间，谁都别把穿透打开
let isManualPassthrough = false;  // 主进程广播的"强制穿透"锁
let lockEl = null;                // 左上角的小锁按钮（injectChrome 里创建）
let lockHoverHit = false;         // 光标当前是否停在小锁上（锁定时唯一允许的可点区域）

let hitboxEl = null;              // 命中盒元素（injectChrome 里创建）
let hitZone = HITBOX_FALLBACK;    // 生效中的命中盒参数
let extraEls = [];                // 兜底：命中盒之外仍要保持可点的区域
let lastPoint = { x: -1, y: -1 }; // 最后一次已知的光标位置（视口 CSS 像素）

const SAFETY_RECHECK_MS = 1000;   // 可点态下的低频兜底复核，设 0 关闭
const POINTER_THROTTLE_MS = 16;   // 光标坐标上报节流（≈60fps），避免 mousemove 洪水

/* ---------------- 可交互矩形：只算矩形，绝不读像素 ---------------- */

function rectOf(el) {
  if (!el || typeof el.getBoundingClientRect !== 'function') return null;
  const r = el.getBoundingClientRect();
  if (!r || !(r.width > 0) || !(r.height > 0)) return null;
  return r;
}

function inRect(r, x, y) {
  return !!r && x >= r.left && x <= r.right && y >= r.top && y <= r.bottom;
}

/**
 * 量出"现在该可点的所有矩形"：主命中盒 + 所有 .js-interactive 元素 + 兜底选择器。
 * 坐标系就是窗口内容区（页面铺满窗口，getBoundingClientRect 直接可用）。
 */
function collectRects() {
  const out = [];
  const push = (el) => {
    const r = rectOf(el);
    if (!r) return;                                   // display:none / 折叠容器 → 跳过
    out.push({
      x: Math.round(r.left), y: Math.round(r.top),
      w: Math.round(r.width), h: Math.round(r.height),
    });
  };
  push(hitboxEl);
  const cls = hitZone.interactiveClass || 'js-interactive';
  try {
    document.querySelectorAll('.' + cls).forEach(push);
  } catch (err) { /* 类名写错不致命 */ }
  for (let i = 0; i < extraEls.length; i += 1) push(extraEls[i]);
  return out;
}

/** 发一次矩形列表。空数组也是有效心跳（渲染层活着，只是暂时没有可点区域）。 */
function sendRects() {
  let rects = [];
  try { rects = collectRects(); } catch (err) { rects = []; }
  ipcRenderer.send('pet:rects', rects);
}

let pointerTimer = null;
let pointerPending = null;

function flushPointer() {
  if (pointerTimer) { clearTimeout(pointerTimer); pointerTimer = null; }
  const p = pointerPending;
  pointerPending = null;
  if (!p) return;
  ipcRenderer.send('pet:pointer', { x: Math.round(p.x), y: Math.round(p.y) });
}

/**
 * 报光标坐标给主进程（主进程按矩形列表判定可点/穿透）。
 * immediate=true 用于 mouseleave / 拖拽收尾这类"必须立刻定性"的场合。
 */
function reportPointer(x, y, immediate) {
  if (typeof x !== 'number' || typeof y !== 'number') return;
  if (!isFinite(x) || !isFinite(y)) return;
  lastPoint.x = x;
  lastPoint.y = y;
  syncLockHover(x, y);
  pointerPending = { x: x, y: y };
  if (immediate) { flushPointer(); return; }
  if (pointerTimer) return;
  pointerTimer = setTimeout(flushPointer, POINTER_THROTTLE_MS);
}

/** 强制穿透期间唯一的例外：光标停在小锁按钮上 → 申请临时可点。 */
function syncLockHover(x, y) {
  let onLock = false;
  if (isManualPassthrough) onLock = inRect(rectOf(lockEl), x, y);
  if (onLock === lockHoverHit) return;
  lockHoverHit = onLock;
  ipcRenderer.send('win:lock-hover', onLock);
}

/** 配置变更 / 状态回落时：立即重发矩形 + 用最后已知坐标重新定性一次。 */
let refreshHover = function () {
  sendRects();
  if (lastPoint.x >= 0 && lastPoint.y >= 0) reportPointer(lastPoint.x, lastPoint.y, true);
};

// 托盘菜单发来的意图，统一翻成页面能听懂的 postMessage
window.addEventListener('DOMContentLoaded', () => {
  const relay = (channel, type) => {
    ipcRenderer.on(channel, () => {
      window.postMessage({ source: 'pet-shell', type: type, action: 'open' }, '*');
    });
  };
  relay('settings:open', 'settings');
  relay('pet:feed', 'feed');
  relay('pet:walk', 'walk');
});

function injectChrome() {
  document.documentElement.classList.add('in-electron');

  const style = document.createElement('style');
  style.id = 'electron-chrome';
  style.textContent = `
    /* 拖窗口只有三处触发点（见 bindWindowDrag 的 DRAG_ZONE）：
       模型画布、状态面板空白、按钮行里的「✥ 拖动」胶囊。
       不用 -webkit-app-region: drag —— 窗口平时是"鼠标穿透"，
       原生拖拽区和 setIgnoreMouseEvents 会互相打架，一移就断。
       拖拽由 bindWindowDrag() 自己算屏幕坐标、主进程 win.setPosition。 */
    #live2d-container,
    #live2d-container canvas { cursor: grab; }
    #live2d-container:active,
    #live2d-container canvas:active { cursor: grabbing; }

    .stat-panel { cursor: grab; }
    .stat-panel:active { cursor: grabbing; }

    .drag-pill { -webkit-user-select: none; }
    .drag-pill:active { cursor: grabbing; }

    /* 设置面板标题栏 = 拖窗口的手柄（面板打开时会盖住模型，只能靠它挪窗口） */
    .settings-head, .settings-head h2, .settings-head .settings-mode { cursor: grab; }
    .settings-head:active, .settings-head h2:active, .settings-head .settings-mode:active { cursor: grabbing; }

    /* 关闭键：无边框窗口没有标题栏，右上角给一个（悬停才显形） */
    .electron-close {
      position: fixed; top: 8px; right: 10px; width: 26px; height: 26px;
      z-index: 99999; border-radius: 50%;
      display: flex; align-items: center; justify-content: center;
      font: 15px/1 system-ui, sans-serif; color: #64748b;
      background: rgba(255,255,255,.55);
      border: 1px solid rgba(148,163,184,.35);
      cursor: pointer; opacity: 0; transition: opacity .18s ease, color .18s ease;
      -webkit-app-region: no-drag; -webkit-user-select: none;
    }
    html.in-electron:hover .electron-close { opacity: .85; }
    .electron-close:hover { color: #ef4444; background: #fff; }

    /* 右键菜单：自己画一个（Electron 默认没有上下文菜单，正好用来自定义缩放） */
    .pet-menu {
      position: fixed; z-index: 999997; display: none;
      min-width: 132px; padding: 6px;
      border-radius: 12px;
      background: rgba(255,255,255,.96);
      border: 1px solid rgba(255,175,200,.6);
      box-shadow: 0 12px 28px rgba(90,110,140,.22);
      font: 12.5px/1.4 system-ui, "Microsoft YaHei", sans-serif;
      color: #3f5a72;
      -webkit-app-region: no-drag;
      -webkit-user-select: none;
    }
    .pet-menu.is-open { display: block; }
    .pet-menu-item {
      padding: 7px 10px; border-radius: 8px; cursor: pointer;
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
    }
    .pet-menu-item:hover { background: #fff1f6; color: #e05d87; }
    .pet-menu-item .k { color: #a9b6c6; font-size: 11px; }
    .pet-menu-sep { height: 1px; margin: 4px 6px; background: #ffe3ee; }

    /* 穿透小锁：左上角齿轮右边。穿透状态下也必须能点 —— 靠主进程的 multi-rect
       例外规则（矩形列表里含 #pet-icon-dock，见 passthrough-config.js 的 EXTRA_SELECTORS）。 */
    .pet-lock {
      position: relative;
      width: 26px; height: 26px; padding: 0;
      z-index: 99999;                 /* 压过放大后的画布 */
      display: flex; align-items: center; justify-content: center;
      border: none; border-radius: 50%;
      background: rgba(255,255,255,.72);
      color: #7b8794; font-size: 13px; line-height: 1;
      cursor: pointer;
      box-shadow: 0 2px 8px rgba(120,140,180,.16);
      -webkit-app-region: no-drag;
      transition: background .16s ease, color .16s ease, transform .16s ease;
    }
    .pet-lock:hover { background: #fff; transform: scale(1.06); }
    .pet-lock.is-passthrough { background: rgba(255,238,246,.92); color: #e05d87; }
  `;
  document.head.appendChild(style);

  const close = document.createElement('div');
  close.className = 'electron-close js-interactive';
  close.title = '退出鲸娘桌宠（也可以右键托盘图标）';
  close.textContent = '✕';
  close.addEventListener('click', () => ipcRenderer.send('win:quit'));
  document.body.appendChild(close);

  // 鼠标穿透小锁：🔒 = 可交互，🔓 = 强制穿透（点一下切回来）
  lockEl = document.createElement('button');
  lockEl.type = 'button';
  lockEl.id = 'passthrough-lock';
  lockEl.className = 'pet-lock';
  lockEl.title = '鼠标穿透锁：🔒 可交互 / 🔓 强制穿透（快捷键 Ctrl+Shift+P 也能切）';
  lockEl.textContent = '🔒';
  lockEl.addEventListener('click', (ev) => {
    ev.preventDefault();
    ev.stopPropagation();
    setManualPassthrough(!isManualPassthrough);
  });
  const iconDock = document.getElementById('pet-icon-dock');
  if (iconDock) iconDock.classList.add('js-interactive');   // 左上工具组整块算可点矩形
  (iconDock || document.body).appendChild(lockEl);
  if (iconDock) bindIconDockDrag(iconDock);
  syncLockUI();
  injectHitbox();
}

/* ---------------- 命中盒：宽 70% / 高 85% / 底对齐（见 passthrough-config.js） ----------------
   它只是一块用来量矩形的透明层（pointer-events: none），不参与绘制、不读像素，
   页面上的点击照旧走原来的 DOM（#model-hit 拖窗口、聊天面板、图标组）。            */

function injectHitbox() {
  if (hitboxEl) return;
  hitboxEl = document.createElement('div');
  hitboxEl.id = hitZone.id || 'pet-hitbox';
  hitboxEl.setAttribute('aria-hidden', 'true');
  hitboxEl.style.pointerEvents = 'none';   // 绝不能挡住下面的点击
  hitboxEl.style.background = 'transparent';
  hitboxEl.style.zIndex = '0';
  (document.body || document.documentElement).appendChild(hitboxEl);
  applyHitboxStyle();
  collectExtraEls();
}

function applyHitboxStyle() {
  if (!hitboxEl) return;
  const w = Math.max(1, Math.min(100, (Number(hitZone.widthRatio) || 0.70) * 100));
  const h = Math.max(1, Math.min(100, (Number(hitZone.heightRatio) || 0.85) * 100));
  hitboxEl.style.position = 'fixed';
  hitboxEl.style.margin = '0';
  hitboxEl.style.width = w + '%';
  hitboxEl.style.height = h + '%';
  hitboxEl.style.left = (hitZone.alignCenterX === false) ? '0' : '50%';
  hitboxEl.style.transform = (hitZone.alignCenterX === false) ? 'none' : 'translateX(-50%)';
  hitboxEl.style.top = (hitZone.alignBottom === false) ? '0' : 'auto';
  hitboxEl.style.bottom = (hitZone.alignBottom === false) ? 'auto' : '0';
}

function collectExtraEls() {
  extraEls = [];
  const list = Array.isArray(hitZone.extraSelectors) ? hitZone.extraSelectors : [];
  list.forEach((sel) => {
    try {
      // 用 querySelectorAll：一个选择器可能对应多个按钮（如 #pet-bottom button）
      document.querySelectorAll(sel).forEach((el) => {
        if (el && extraEls.indexOf(el) === -1) extraEls.push(el);
      });
    } catch (err) { /* 选择器写错不致命，忽略 */ }
  });
}

// 图标组只移动 DOM 自身，永远不向主进程发送窗口拖动 IPC。
function bindIconDockDrag(dock) {
  let state = null;
  dock.addEventListener('pointerdown', (ev) => {
    if (ev.button !== 0) return;
    const rect = dock.getBoundingClientRect();
    state = { id: ev.pointerId, target: ev.target, x: ev.clientX, y: ev.clientY,
      left: rect.left, top: rect.top, moved: false };
    // 捕获到最初按下的按钮元素：允许拖出图标范围继续移动，同时保留原按钮 click 目标。
    try { if (state.target && state.target.setPointerCapture) state.target.setPointerCapture(ev.pointerId); } catch (_) {}
  });
  document.addEventListener('pointermove', (ev) => {
    if (!state || state.id !== ev.pointerId) return;
    const dx = ev.clientX - state.x, dy = ev.clientY - state.y;
    if (!state.moved && Math.hypot(dx, dy) < 5) return;
    state.moved = true;
    const maxLeft = Math.max(0, window.innerWidth - dock.offsetWidth);
    const maxTop = Math.max(0, window.innerHeight - dock.offsetHeight);
    dock.style.left = Math.max(0, Math.min(maxLeft, state.left + dx)) + 'px';
    dock.style.top = Math.max(0, Math.min(maxTop, state.top + dy)) + 'px';
    ev.preventDefault();
  }, true);
  const finish = (ev) => {
    if (!state || (ev && ev.pointerId !== state.id)) return;
    if (state.moved) dock.dataset.dragged = '1';
    state = null;
  };
  document.addEventListener('pointerup', finish, true);
  document.addEventListener('pointercancel', finish, true);
  dock.addEventListener('click', (ev) => {
    if (dock.dataset.dragged === '1') {
      delete dock.dataset.dragged;
      ev.preventDefault();
      ev.stopImmediatePropagation();
    }
  }, true);
}

// 锁图标的状态回显：只在主进程广播真相后改，避免"图标先变、窗口没变"
function syncLockUI() {
  if (!lockEl) return;
  lockEl.textContent = isManualPassthrough ? '🔓' : '🔒';
  lockEl.classList.toggle('is-passthrough', isManualPassthrough);
  lockEl.title = isManualPassthrough
    ? '当前：强制穿透（鼠标穿过窗口）。点一下 / Ctrl+Shift+P 恢复交互'
    : '当前：正常交互。点一下切换为强制穿透';
}

function bindHitboxHover() {
  // 事件驱动 + 心跳：光标一动就报坐标（16ms 节流），矩形列表每 heartbeatMs 重发一次。
  // 穿透态下窗口照样收得到 mousemove（主进程用的 setIgnoreMouseEvents(true, {forward:true})），
  // 所以主进程不需要去轮询系统光标 —— 这是省电的关键。
  const flush = () => reportPointer(lastPoint.x, lastPoint.y, true);

  document.addEventListener('mousemove', (ev) => {
    reportPointer(ev.clientX, ev.clientY, false);
  }, { passive: true });

  // 指针离开窗口：穿透态下靠 forward 转发的 mouseleave，正常态系统也会给。
  // 但这条事件不可信 —— 每次窗口在"穿透 / 可点"之间切换，Chromium 都会补发一条假
  // mouseleave（指针其实没动）。所以拿到它先不当作"离开"，回主进程问一次真实光标位置再审。
  // 一次 mouseleave 一次查询，不是轮询。
  document.addEventListener('mouseleave', () => {
    ipcRenderer.invoke('pet:cursor').then((p) => {
      if (p && typeof p.x === 'number' && typeof p.y === 'number') reportPointer(p.x, p.y, true);
      else reportPointer(-1, -1, true);
    }).catch(() => { reportPointer(-1, -1, true); });
  });

  // 窗口失焦 / 尺寸变化：矩形跟着变，立即重发并重判
  window.addEventListener('blur', () => { refreshHover(); });
  window.addEventListener('resize', () => { setTimeout(refreshHover, 0); });

  // 拖窗口时窗口跟着光标跑，最后一条 mousemove 可能留在盒内；
  // 松手后按真实位置重报一次，避免状态"粘"在可点。
  ['pointerup', 'mouseup', 'click'].forEach((name) => {
    window.addEventListener(name, () => { setTimeout(flush, 0); }, true);
  });

  // 心跳：每 100ms 重发一次可交互矩形。
  // 主进程拿它当存活信号 —— 超过 RECT_STALE_MS 收不到就直接放回穿透，
  // 这样渲染层崩了也不会有一个隐形窗口挡住整块桌面。
  const beat = Math.max(30, Math.min(2000, Math.round(Number(hitZone.heartbeatMs) || 100)));
  sendRects();
  setInterval(sendRects, beat);

  // 低频兜底（默认 1s，只在"可点"态跑）：lastPoint 可能过期（窗口被代码挪动、事件没送到），
  // 拿过期坐标复核会把窗口锁死在错误的档位上，所以回主进程要一次真实光标。
  if (SAFETY_RECHECK_MS > 0) {
    setInterval(() => {
      if (ignoring) return;
      ipcRenderer.invoke('pet:cursor').then((p) => {
        if (p && typeof p.x === 'number' && typeof p.y === 'number') reportPointer(p.x, p.y, true);
      }).catch(() => {});
    }, SAFETY_RECHECK_MS);
  }
}

/* 右键菜单已经搬到主进程（main.js 的 bindContextMenu()：webContents 的 contextmenu
   + Menu.popup()），这里不再自己画 DOM 菜单 —— 原因见那边注释。 */

/* 中键 = 手动穿透锁开关：只发一条 IPC，状态以主进程为准 */
function toggleManualPassthrough() {
  ipcRenderer.send('win:toggle-manual-passthrough');
}

/* 手动优先锁定（Manual Lock）：真正的"强制穿透"。
   状态以主进程为准：这里先标记，主进程落完 setIgnoreMouseEvents(true) 后会回声确认。 */
function setManualPassthrough(on) {
  isManualPassthrough = !!on;
  if (isManualPassthrough) {
    draggingWindow = false;      // 清掉残留拖拽态，否则拖拽守卫会挡
    ignoring = true;
  } else {
    lockHoverHit = false;
  }
  ipcRenderer.send('win:manual-passthrough', isManualPassthrough);
  console.info("[passthrough] 手动穿透锁 -> " + (isManualPassthrough ? "ON（Ctrl+Shift+P 解除）" : "OFF"));
}

function toggleManualPassthroughLock() {
  setManualPassthrough(!isManualPassthrough);
}

/* ------------------------------------------------------------------------ */
/* 右键长按拖拽窗口                                                          */
/*                                                                          */
/* 为什么不用 -webkit-app-region: drag：这个窗口默认在"鼠标穿透"状态，        */
/* 原生拖拽区和 setIgnoreMouseEvents 会互相打架，按住后一移就断。            */
/* 改成自己算：                                                             */
/*   右键按下 → 记住屏幕坐标                                                 */
/*   移动超过 4px（算"长按"而不是"点一下"）→ 关穿透 + 通知主进程开始拖        */
/*   之后每帧把屏幕坐标发给主进程 → 主进程 win.setPosition 跟手               */
/*   松开右键 → 结束，并按当前位置重新判定穿透                                */
/* 用 screenX/screenY 而不是 clientX：窗口本身在动，相对坐标会漂。            */
/* ------------------------------------------------------------------------ */
/* ------------------------------------------------------------------------ */
/* 窗口拖拽（三种触发方式，都走同一套 IPC）                                   */
/*   ① 右键按住拖（原方案，保留）                                             */
/*   ② Alt + 左键拖：按住 Alt 时 hover 逻辑会临时整窗不穿透，所以哪里都能拖     */
/*   ③ 拖拽区左键拖：整块模型画布（按住模型身体）+「✥ 拖动」胶囊 + 状态条空白    */
/*                                                                          */
/* 为什么不用 -webkit-app-region: drag：窗口默认是鼠标穿透状态，原生拖拽区和   */
/* setIgnoreMouseEvents 会互相打架，按住后一移就断。改成自己算：              */
/*   按下 → 记屏幕坐标 → 超过阈值 → 关穿透 + focus + win:drag-start →         */
/*   之后每帧把屏幕坐标发给主进程，由它 win.setPosition → 松开恢复智能穿透      */
/* 用 screenX/screenY：窗口本身在动，clientX/Y 会漂。                          */
/* ------------------------------------------------------------------------ */
function bindWindowDrag() {
  const isTextTarget = (t) =>
    !!t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable);
  // 设置面板铺满整个窗口，盖住了 #model-hit；不把它的标题栏也当拖拽区，
  // 面板一开就没法挪窗口了（点哪里都被 overlay 吃掉）。
  const DRAG_ZONE = '#model-hit, .settings-head';
  const NO_DRAG_IN_ZONE = 'button, input, textarea, select, a, .stat-track, .chat-fab';

  let mode = null;                   // 'right' | 'alt' | 'zone'
  let dragging = false;              // 真的在拖
  let start = { x: 0, y: 0 };
  let raf = 0;
  let pending = null;

  let modelLast = null;   // 拖模型时用来算增量

  const flush = () => {
    raf = 0;
    if (!pending) return;
    const d = pending;
    pending = null;
    if (modelDragMode) {
      // 全屏模式下窗口铺满屏幕，绝不能移窗口——把位移交给页面去挪模型。
      // pending 里是屏幕坐标，这里自己算增量（主进程那条链路是它自己算的）。
      if (!modelLast) { modelLast = { x: d.screenX, y: d.screenY }; return; }
      const dx = d.screenX - modelLast.x;
      const dy = d.screenY - modelLast.y;
      modelLast = { x: d.screenX, y: d.screenY };
      if (dx || dy) {
        window.postMessage({ source: 'pet-shell', type: 'model-drag', action: 'move', dx: dx, dy: dy }, '*');
      }
      return;
    }
    ipcRenderer.send('win:drag-move', d);
  };

  const stop = (clientX, clientY, why) => {
    if (!mode) return;
    try { console.info('[dragwin] stop:', why || '?', 'dragging=' + dragging); } catch (e) {}
    mode = null;
    if (dragging) {
      dragging = false;
      if (raf) { cancelAnimationFrame(raf); raf = 0; }
      pending = null;
      if (modelDragMode) {
        modelLast = null;
        window.postMessage({ source: 'pet-shell', type: 'model-drag', action: 'end' }, '*');
      } else {
        ipcRenderer.send('win:drag-end');
      }
      // 通知页面：松手了 → 擦眼泪 / 拍拍胸口 → 回 Idle
      window.postMessage({ source: 'pet-shell', type: 'drag', action: 'end' }, '*');
    }
    draggingWindow = false;
    // 窗口已经挪到别处了，按松开时的坐标重新判一次"落在哪块矩形里"
    if (clientX != null && clientY != null) {
      reportPointer(clientX, clientY, true);
    } else {
      reportPointer(-1, -1, true);
    }
  };

  document.addEventListener(
    'mousedown',
    (ev) => {
      if (mode) return;                         // 已经在拖了
      if (ev.target && ev.target.closest && ev.target.closest('#pet-icon-dock')) return;
      // 穿透状态绝不启动身体拖动（可点时才会收到 mousedown）
      if (ignoring) return;

      if (ev.button !== 0) return;
      const zoneHit = !!(ev.target && ev.target.closest && ev.target.closest(DRAG_ZONE));
      if (!zoneHit) return;
      // 拖拽区里的按钮/轨道/输入框照常工作，不抢它们的点击
      if (ev.target && ev.target.closest && ev.target.closest(NO_DRAG_IN_ZONE)) return;

      mode = 'zone';
      dragging = false;
      start = { x: ev.screenX, y: ev.screenY };
      if (mode === 'zone') ev.preventDefault();
    },
    true
  );

  document.addEventListener(
    'mousemove',
    (ev) => {
      if (!mode) return;

      // 在窗口外面松开时会丢 mouseup，靠 buttons 位兜底结束
      if (typeof ev.buttons === 'number') {
        const need = mode === 'right' ? 4 : 1;
        if ((ev.buttons & need) === 0) {
          stop(ev.clientX, ev.clientY, 'buttons=0');
          return;
        }
      }

      const dx = ev.screenX - start.x;
      const dy = ev.screenY - start.y;

      if (!dragging) {
        const threshold = 5;
        if (Math.hypot(dx, dy) < threshold) return;
        dragging = true;
        draggingWindow = true;
        // 主进程收到 win:drag-start 会立刻上 drag hold（拖拽期间不许被打回穿透）
        ipcRenderer.send('win:drag-start', { screenX: start.x, screenY: start.y });
        // 通知页面：开始拖了 → 页面那边立刻让模型哭、停 Idle
        modelLast = { x: ev.screenX, y: ev.screenY };
        window.postMessage({ source: 'pet-shell', type: 'drag', action: 'start' }, '*');
      }

      pending = { screenX: ev.screenX, screenY: ev.screenY };
      if (!raf) raf = requestAnimationFrame(flush);    // 每帧最多发一次，别刷爆 IPC
    },
    true
  );

  document.addEventListener(
    'mouseup',
    (ev) => {
      if (!mode) return;
      const need = mode === 'right' ? 2 : 0;
      if (ev.button !== need) return;
      stop(ev.clientX, ev.clientY, 'mouseup');
    },
    true
  );

  // 兜底：窗口失焦当结束，免得状态卡在"拖拽中"。
  // 注意**不能**用 mouseleave 收尾：拖拽时窗口跟着光标跑，光标经常一瞬落到窗外，
  // 那样每一拖都会被当场掐断（表现就是"拖起来哭一下就没了"，窗口也不跟手）。
  // 同理，**已经在拖**的时候失焦也不能收尾：拖拽开始时的 win.focus() 会打断原来的焦点，
  // blur 一到就把拖拽掐死——这才是"拖起来不哭"的真凶。只有"按下了还没拖动"才用它清理。
  window.addEventListener('blur', () => { if (mode && !dragging) stop(null, null, 'blur'); });

  // 右键菜单由主进程弹（Menu.buildFromTemplate + Menu.popup()），这里只转发一次。
  // 两条触发路径（主进程的 webContents contextmenu 事件、这里的 IPC）在主进程按时间戳去重。
  // 拦掉默认的 Chromium 菜单，免得系统菜单和我们的菜单叠在一起。
  document.addEventListener('contextmenu', (ev) => {
    ev.preventDefault();
    ipcRenderer.send('win:show-context-menu');
  });

  /* 中键快捷穿透：
     - 和托盘里的「锁定窗口可点」是同一个动作：
         自动档（指着命中盒才可点）  ⇄  锁定可点（整窗都能点）
       —— 卡在"点不到她"的时候按一下中键就能救回来，再按一下回到自动档；
     - 必须 preventDefault，否则 Chromium 会进"中键自动滚动"模式；
     - auxclick 也要拦，Windows 上中键默认粘贴；
     - 只认真正的中键按下，不参与拖拽（button===1 不进 bindWindowDrag 的 mode）。
     状态只由主进程一处维护（manualPassthrough），这里只发一条 IPC，
     避免"页面以为锁了、主进程以为没锁"这种两套状态打架的老坑。 */
  document.addEventListener('mousedown', (ev) => {
    if (ev.button !== 1) return;
    ev.preventDefault();
    ev.stopPropagation();
    if (dragging || mode) return;            // 拖窗口途中不切，免得拖到一半状态翻转
    ipcRenderer.send('win:toggle-manual-passthrough');   // 中键 = 手动穿透锁开关
  }, true);
  document.addEventListener('auxclick', (ev) => {
    if (ev.button === 1) ev.preventDefault();
  }, true);
}

window.addEventListener('DOMContentLoaded', () => {
  injectChrome();
  bindHitboxHover();
  bindWindowDrag();
});

// 命中盒参数由主进程下发（唯一真相在 passthrough-config.js）
ipcRenderer.on('pet:config', (_evt, cfg) => {
  if (!cfg) return;
  const box = cfg.hitbox || {};
  hitZone = {
    id: cfg.hitboxId || hitZone.id,
    widthRatio: Number(box.widthRatio) || hitZone.widthRatio,
    heightRatio: Number(box.heightRatio) || hitZone.heightRatio,
    alignBottom: box.alignBottom !== false,
    alignCenterX: box.alignCenterX !== false,
    extraSelectors: Array.isArray(cfg.extraSelectors) ? cfg.extraSelectors : hitZone.extraSelectors,
    interactiveClass: cfg.interactiveClass || hitZone.interactiveClass,
    heartbeatMs: Number(cfg.heartbeatMs) || hitZone.heartbeatMs,
  };
  if (hitboxEl && hitZone.id) hitboxEl.id = hitZone.id;
  applyHitboxStyle();
  collectExtraEls();
  refreshHover();
});

ipcRenderer.on('passthrough:state', (_evt, on) => {
  // 主进程是唯一能真正改窗口穿透的地方，所以它的回声就是"当前真相"：
  // 两个方向都要同步，只同步 on=true 会让 ignoring 长期偏向 false，
  // 下一次手动切换就会被"状态没变"短路掉。
  ignoring = !!on;
});

// 手动穿透锁的真相（中键 / 托盘 / Ctrl+Shift+P 都会广播到这里）
ipcRenderer.on('passthrough:manual', (_evt, on) => {
  isManualPassthrough = !!on;
  if (isManualPassthrough) {
    ignoring = true;                  // 窗口现在是真的穿透
  } else {
    // 解除锁定后按最后一次坐标重判：主进程会按真实位置重算并回声
    refreshHover();
  }
  console.info('[passthrough] 锁状态同步 →', isManualPassthrough ? 'ON' : 'OFF');
  syncLockUI();
});

// 注意：原 `passthrough:lock-hover` 监听已移除 —— 主进程从不发这条通道，
// lockHoverHit 由本地 syncLockHover() 自己维护（IPC 审计 2026-10 一致性清理）。

// 托盘里的「锁定窗口可点」：true = 整窗可点（主进程用 manual hold 实现）
ipcRenderer.on('win:passthrough-state', (_evt, locked) => {
  inputLocked = !!locked;
  ipcRenderer.send('win:ui-lock', inputLocked);   // 同步锁死自动判定
  refreshHover();
});

// 游戏模式：主进程托盘勾选 → 原样转成页面认得的 pet-shell 消息，
// 页面只负责切 body 的 class，这里不碰任何显隐/穿透逻辑。
ipcRenderer.on('game:mode', (_evt, on) => {
  window.postMessage({ source: 'pet-shell', type: 'game-mode', action: on ? 'on' : 'off' }, '*');
});

contextBridge.exposeInMainWorld('petDesktop', {
  isElectron: true,
  // 页面用于摸摸头前置拦截：自动穿透和手动强制穿透时都禁止触发。
  isPointerPassthrough: () => isManualPassthrough || ignoring,
  quit: () => ipcRenderer.send('win:quit'),
  hide: () => ipcRenderer.send('win:hide'),
  togglePassthrough: () => ipcRenderer.send('win:toggle-passthrough'),
  // 手动穿透锁：true = 强制穿透（自动探针全部闭嘴），false = 回到自动档
  setManualPassthrough: (on) => setManualPassthrough(!!on),
  isManualPassthrough: () => isManualPassthrough,
  // 全屏覆盖模式：拖拽改为移动模型（窗口不动）
  setModelDrag: (on) => { modelDragMode = !!on; },
  // 页面想临时推一把穿透状态：交给主进程的 nudge hold（1.2s 后自动交回判定）
  setPassthrough: (on) => ipcRenderer.send('win:set-passthrough', !!on),
  setAlwaysOnTop: (on) => ipcRenderer.send('win:always-on-top', !!on),
  // 一键变身时把窗口调高一点（大鲸鱼太占地方）：主进程负责夹到屏幕内
  setWindowHeight: (h) => ipcRenderer.send('win:set-height', Number(h) || 0),
  // 方案 B：模型滚轮放大时把透明窗口一起撑大（主进程夹进屏幕工作区，并以窗口中心为基点）
  setContentSize: (w, h) => ipcRenderer.send('win:content-size', {
    width: Number(w) || 0,
    height: Number(h) || 0
  }),
  // 设置面板的「重启后端」：主进程杀掉再拉起 uvicorn
  restartBackend: () => ipcRenderer.send('backend:restart'),
  setInputLock: (on) => {
    inputLocked = !!on;
    ipcRenderer.send('win:ui-lock', inputLocked);   // 主进程据此上/下 ui hold
    refreshHover();
  },
  // 游戏模式状态回告：页面（localStorage 才是真相）→ 主进程，用来对齐托盘勾选
  reportGameMode: (on) => ipcRenderer.send('game:state', !!on),
  openExternal: (url) => ipcRenderer.send('shell:open-external', String(url || '')),
  // 主进程广播的"正在拖窗口"状态：true = 拖起来了（页面立刻哭），false = 松手了
  onCry: (cb) => {
    if (typeof cb !== 'function') return;
    ipcRenderer.on('pet:cry', (_evt, on) => {
      try { cb(!!on); } catch (e) { /* 页面自己的错自己吞 */ }
    });
  },
  // 新增：左上角图标拖拽窗口（窗口怎么变形都能拖）
  dragFromIconStart: (pos) => ipcRenderer.send('win:drag-from-icon-start', pos),
  dragFromIconMove: (pos) => ipcRenderer.send('win:drag-from-icon-move', pos),
  dragFromIconEnd: () => ipcRenderer.send('win:drag-from-icon-end'),
  // 触摸互动：页面每 100ms 把当前六个热区矩形推给主进程（兼作心跳）。
  // 主进程 500ms 收不到就无条件恢复穿透 —— 渲染层崩了也不许一个透明窗锁死桌面。
  hotzones: (list) => ipcRenderer.send('pet:hotzones', Array.isArray(list) ? list : []),
  // ---- 语音输入（按 N 说话）----
  // 让主进程开始一次「录音 → 转写」，结果通过 onVoiceText 回来
  voiceListen: () => ipcRenderer.send('voice:listen'),
  onVoiceState: (cb) => {
    if (typeof cb !== 'function') return;
    ipcRenderer.on('voice:state', (_evt, state) => {
      try { cb(String(state || '')); } catch (e) { /* ignore */ }
    });
  },
  onVoiceText: (cb) => {
    if (typeof cb !== 'function') return;
    ipcRenderer.on('voice:text', (_evt, text) => {
      try { cb(String(text == null ? '' : text)); } catch (e) { /* ignore */ }
    });
  },
});
