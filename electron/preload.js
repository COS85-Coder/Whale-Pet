// preload：页面与主进程之间唯一的桥。
// 只做三件事：① 注入拖拽条和关闭按钮的样式 ② 鼠标穿透的智能开关 ③ 暴露极少量 ipc
//
// 注意：这里能碰 DOM，但拿不到页面里的变量（contextIsolation 开着），
// 所以不会污染前端逻辑。

const { contextBridge, ipcRenderer } = require('electron');

// 判"这块地方可点"：聊天气泡、输入框、按钮、模型画布（要能按住拖窗口）、关闭键、悬浮鲸鱼、状态面板
const INTERACTIVE =
  'a, button, input, textarea, select, label, [contenteditable="true"],' +
  '.bubble, #chat-log, .chat-log, .composer, .chat-card, .chat-panel, .chat-head,' +
  '#model-hit,' +
  '.electron-close, .chat-close, .chat-fab,' +
  '.action-dock, .action-btn, .pet-menu, .pet-menu-item,' +
  '.stat-panel, .pet-drag-zone, .expr-dock, .expr-chip, .expr-clear,' +
  '.settings-overlay, .settings-panel, #set-persona, .gear-btn, .pet-lock, #pet-icon-dock';

let ignoring = true;        // 主进程初始就是"穿透"
let modelDragMode = false;  // 全屏透明覆盖：拖拽改成移动模型，不再动窗口
let passthroughLocked = false;   // 用户手动开了穿透：没指着 UI 时保持穿透，指着 UI 时照常放行
let passthroughForced = false;    // 手动把穿透强制打开（hover 仍可临时解除）
let inputLocked = false;         // 设置面板/菜单打开时：强制不穿透（页面控制）
let draggingWindow = false;      // 拖拽窗口期间，谁都别把穿透打开
let altHeld = false;             // 按住 Alt：整窗临时变成可拖拽区（不再穿透）
let menuOpen = false;            // 自定义右键菜单开着：整窗锁死"可点"，自动轮询一律不生效
// 手动切换穿透后的优先级窗口：这 1 秒内 40ms 轮询 / hover 判断都闭嘴，
// 否则用户刚点完"切换穿透"，下一次 elementFromPoint 立刻把状态打回去。
let manualUntil = 0;
let manualValue = false;
const MANUAL_HOLD_MS = 1000;
// 手动优先锁定（Manual Lock）：用户显式要求"强制穿透"。
// 一旦为 true，所有自动判定（hover / 40ms 光标探针 / pointerup 复判 / 500ms 复核）
// 第一步就 return，绝不覆盖主进程已设置的穿透状态。
// 只能由中键、右键菜单、托盘、Ctrl+Shift+P 显式解除。
let isManualPassthrough = false;
let lockEl = null;               // 左上角的小锁按钮（injectChrome 里创建）
let lockHoverHit = false;        // 光标当前是否停在小锁上（锁定时唯一允许的可点区域）
let refreshHover = function () {};

// force = true：这次判决来自"锁"（菜单/输入锁/手动操作），跳过所有抑制规则直接落地
function setIgnore(next, force) {
  if (isManualPassthrough && !force) return;   // 手动锁：自动判决一律作废
  if (!force) {
    if (inputLocked && next === true) return;   // 面板开着：不许悄悄变回穿透
    if (draggingWindow && next === true) return;   // 拖拽中绝不允许被打回穿透
    if (menuOpen && next === true) return;         // 菜单开着：不许穿透，否则菜单点不动
    if (manualUntil > performance.now()) return;   // 手动优先级窗口内，自动逻辑全部闭嘴
  }
  // force 时不跳过"状态没变"的短路：ignoring 可能被主进程探针偷偷改过
  // （光标离开窗口时主进程直接 setIgnoreMouseEvents(true)，页面这边并不知道），
  // 短路掉就等于"点了没反应"，用户只能再点第二次才生效 —— 这就是"延迟感"的真凶。
  if (next === ignoring) {
    if (force) ipcRenderer.send('win:ignore', next);
    return;
  }
  ignoring = next;
  ipcRenderer.send('win:ignore', next);
}

// 托盘菜单发来的意图，统一翻成页面能听懂的 postMessage
window.addEventListener('DOMContentLoaded', () => {
  const relay = (channel, type) => {
    ipcRenderer.on(channel, () => {
      window.postMessage({ source: 'pet-shell', type: type, action: 'open' }, '*');
    });
  };
  relay('settings:open', 'settings');
  relay('pet:feed', 'feed');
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

    /* 穿透小锁：左上角齿轮右边。穿透状态下也必须能点 —— 靠 40ms 探针的
       "命中锁按钮就强制解除穿透"例外规则（见 evaluate 里的 isManualPassthrough 分支）。 */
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
  close.className = 'electron-close';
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
  (iconDock || document.body).appendChild(lockEl);
  if (iconDock) bindIconDockDrag(iconDock);
  syncLockUI();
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

function bindHoverSwitch() {
  // mousemove 能被穿透到页面（主进程用了 forward: true），
  // 所以我们能实时知道"鼠标现在是不是指着可点的东西"：
  //   指着聊天框 / 拖拽条 → 关掉穿透，让点击和拖拽落在页面上
  //   指着空白/模型/桌面   → 打开穿透，点击穿过去
  let last = { x: -1, y: -1 };
  let dragging = false;             // 正在拖窗口时绝不能被改回"穿透"

  function evaluate(force) {
    // ★ 最高优先级例外：手动穿透锁开着时，其它自动判定全部闭嘴，
    //   **但光标命中左上角小锁按钮必须临时解除穿透**，否则点了锁就再也点不到窗口。
    if (isManualPassthrough) {
      const el = (last.x >= 0 && last.y >= 0) ? document.elementFromPoint(last.x, last.y) : null;
      const lockHit = !!(el && el.closest && el.closest('#passthrough-lock'));
      if (lockHit !== lockHoverHit) {
        lockHoverHit = lockHit;
        ipcRenderer.send('win:lock-hover', lockHit);   // 主进程按需临时关/开穿透
      }
      return;
    }
    lockHoverHit = false;
    // 优先级：菜单/输入锁 > 手动优先级窗口 > 拖拽/Alt > hover 命中
    if (menuOpen) { setIgnore(false, true); return; }        // 菜单开着：强制可点
    if (inputLocked) { setIgnore(false, true); return; }      // 输入锁优先于一切 hover 判断
    if (manualUntil > performance.now()) {                    // 手动切换的 1 秒保护期
      setIgnore(manualValue, true);
      return;
    }
    if (dragging) { if (force) setIgnore(false, true); return; }
    if (altHeld) { setIgnore(false, true); return; }     // 按住 Alt = 整窗可拖，别再穿透
    if (last.x < 0 || last.y < 0) { setIgnore(true, !!force); return; }
    const el = document.elementFromPoint(last.x, last.y);
    const hit = !!(el && el.closest && el.closest(INTERACTIVE));
    // force=true：即使"页面以为的状态"没变也照样发一次 IPC。
    // 因为主进程探针在光标离开窗口时会偷偷 setIgnoreMouseEvents(true)，
    // 页面这边的 ignoring 就变旧了；只比对 ignoring 会把 IPC 短路掉，
    // 于是点完一次之后窗口一直"可点"，必须把鼠标移出窗口才恢复穿透。
    setIgnore(!hit, !!force);
    // 指着 UI 时无论有没有手动穿透，都临时放行；离开 UI 自然回到穿透
    if (!hit && passthroughForced) setIgnore(true, !!force);
  }

  refreshHover = evaluate;

  // Alt 的按下/松开要立刻重判一次，否则第一下按不住（穿透状态下 mousedown 根本到不了页面）
  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Alt' && !altHeld) { altHeld = true; evaluate(); }
  }, true);
  document.addEventListener('keyup', (ev) => {
    if (ev.key === 'Alt') { altHeld = false; evaluate(); }
  }, true);
  window.addEventListener('blur', () => { altHeld = false; });
  document.addEventListener('mousemove', (ev) => { if (altHeld && !dragging) setIgnore(false); }, { passive: true });

  document.addEventListener(
    'mousemove',
    (ev) => {
      last.x = ev.clientX;
      last.y = ev.clientY;
      evaluate();
    },
    { passive: true }
  );

  // ★ 关键兜底：Windows 上窗口一旦开了"鼠标穿透"（WS_EX_TRANSPARENT），
  //   系统就不再把 mousemove 发给这个窗口了 —— forward:true 也救不回来，
  //   于是"靠 hover 关掉穿透"就死锁：永远收不到 hover，也就永远关不掉穿透，
  //   用户点什么都没反应（表现为"整个桌宠像贴图一样戳不动"）。
  //   解法：主进程用轮询读系统光标坐标，把坐标推给这里；我们用 elementFromPoint
  //   自己判命中（DOM 命中不需要真鼠标事件），再告诉主进程"要不要穿透"。
  ipcRenderer.on('win:cursor', (_evt, x, y) => {
    if (dragging) return;
    last.x = x;
    last.y = y;
    evaluate();
  });

  // 按下的一瞬间再复核一次：拖拽条必须在这时候是非穿透状态，否则按不住
  document.addEventListener(
    'pointerdown',
    (ev) => {
      last.x = ev.clientX;
      last.y = ev.clientY;
      dragging = true;
      holdPress();              // 800ms 硬超时兜底，防止 pointerup 丢了就永久卡死
      evaluate();
      if (ev.target && ev.target.closest && ev.target.closest('#live2d-container')) {
        setIgnore(false);
      }
    },
    true
  );

  const endDrag = () => { dragging = false; clearWatch(); evaluate(); };
  window.addEventListener('pointerup', endDrag, true);
  window.addEventListener('pointercancel', endDrag, true);
  window.addEventListener('blur', () => { dragging = false; clearWatch(); });

  // 点完之后立刻按"当前鼠标位置"重判一次穿透，并在随后几帧再补几次。
  // 原因有两个：
  //   1) pointerup 在"点菜单项/点完立刻变穿透"时可能根本收不到，dragging 会卡住；
  //   2) Windows 的命中测试是按鼠标事件算的，刚改完 EXSTYLE 需要下一次判定才生效。
  // 所以点在桌宠身上之后，只要鼠标停在空白处，就应该立刻恢复穿透，不用把鼠标移出窗口。
  function releaseNow(ev) {
    if (ev && typeof ev.clientX === 'number' && typeof ev.clientY === 'number' &&
        (ev.clientX !== 0 || ev.clientY !== 0)) {
      last.x = ev.clientX;
      last.y = ev.clientY;
    }
    draggingWindow = false;
    dragging = false;
    clearWatch();
    [0, 60, 200, 480].forEach(function (ms) {
      setTimeout(function () { if (!dragging) evaluate(true); }, ms);
    });
  }
  ['pointerup', 'pointercancel', 'mouseup', 'click'].forEach(function (name) {
    window.addEventListener(name, releaseNow, true);
    document.addEventListener(name, releaseNow, true);
  });

  // 按下时必须暂停"自动判穿透"，否则按住的一瞬间会被判成空白打回穿透。
  // 但 pointerup 可能永远收不到：点菜单项时窗口中途变成穿透，抬起事件直接漏到桌面，
  // dragging 就永久卡在 true → 之后所有自动切换全哑火（表现就是"点完要等很久/很久没反应"）。
  // 所以加个硬超时，最长 800ms 一定解锁。
  let pressTimer = 0;
  function clearWatch() { if (pressTimer) { clearTimeout(pressTimer); pressTimer = 0; } }
  function holdPress() {
    clearWatch();
    pressTimer = setTimeout(() => { pressTimer = 0; dragging = false; evaluate(); }, 800);
  }

  // 兜底：鼠标不动、但窗口自己移动过（拖拽/切屏）时状态会残留，
  // 每 500ms 用最后的坐标复核一次，保证"指哪打哪"。
  // 带 force：页面这边的 ignoring 可能比主进程慢半拍（主进程会偷偷改），
  // 不强制重发的话，这一次判决会被"状态没变"短路掉。
  setInterval(function () { if (!dragging) evaluate(true); }, 500);

  document.addEventListener('mouseleave', () => {
    if (!dragging) setIgnore(true);
  });
}

/* ------------------------------------------------------------------------ */
/* 自定义右键菜单（缩放 + 动作面板 + 退出）                                  */
/* Electron 本身不弹上下文菜单，这里自己画一个；菜单项通过 postMessage          */
/* 通知页面（contextIsolation 下这是唯一安全好用的通道）。                     */
/* ------------------------------------------------------------------------ */
let menuEl = null;
let menuOpenedAt = 0;   // 防止"同一次右键"被 mouseup 和 contextmenu 连续开关两次

function buildMenu() {
  const menu = document.createElement('div');
  menu.className = 'pet-menu';

  function addRow(label, icon, onClick) {
    const it = document.createElement('div');
    it.className = 'pet-menu-item';
    it.innerHTML = '<span>' + label + '</span><span class="k">' + icon + '</span>';
    it.addEventListener('click', (ev) => {
      ev.stopPropagation();
      hideMenu();
      try { onClick(); } catch (e) { /* 菜单项失败不该拖垮窗口 */ }
    });
    menu.appendChild(it);
    return it;
  }

  function addSep() {
    const sep = document.createElement('div');
    sep.className = 'pet-menu-sep';
    menu.appendChild(sep);
  }

  // 只放四件事：设置、喂饭、显隐、退出。开发用的一次性开关都收进快捷键里了。
  addRow('⚙ 打开设置面板', '⚙', () => {
    window.postMessage({ source: 'pet-shell', type: 'settings', action: 'open' }, '*');
  });
  addRow('🍚 喂饭', '🍚', () => {
    window.postMessage({ source: 'pet-shell', type: 'feed', action: 'run' }, '*');
  });
  addSep();
  addRow('👻 隐藏 / 显示桌宠', '👻', () => {
    ipcRenderer.send('win:toggle-visible');
  });
  addRow('🔒 强制鼠标穿透（Ctrl+Shift+P 解除）', '🔒', () => {
    setManualPassthrough(true);      // 菜单只能"开"：开了之后点击就穿透了，靠快捷键/托盘解
  });
  addRow('🖱️ 切换临时穿透（1 秒后回到自动）', '🖱️', () => {
    toggleManualPassthrough();
  });
  addSep();
  addRow('❌ 退出程序', '✕', () => {
    ipcRenderer.send('win:quit');
  });

  document.body.appendChild(menu);
  return menu;
}

function showMenu(x, y) {
  if (!menuEl) menuEl = buildMenu();
  menuEl.classList.add("is-open");
  const w = 150;
  const h = menuEl.offsetHeight || 190;
  menuEl.style.left = Math.max(6, Math.min(x, window.innerWidth - w - 6)) + 'px';
  menuEl.style.top = Math.max(6, Math.min(y, window.innerHeight - h - 6)) + 'px';
  // 关键：立刻锁死"不穿透"，不等 40ms 轮询下一拍。
  // 轮询要靠 elementFromPoint 命中菜单才放行，菜单刚出现的那一两拍里
  // 光标还在原位置（模型/桌面上），会被判成"可穿透"，于是第一下点击就漏到桌面。
  menuOpen = true;
  menuOpenedAt = performance.now();
  setIgnore(false, true);
  ipcRenderer.send('win:ui-lock', true);   // 顺手锁住主进程的光标探针
}

function hideMenu() {
  if (!menuEl || !menuEl.classList.contains("is-open")) return;
  menuEl.classList.remove("is-open");
  menuOpen = false;
  ipcRenderer.send('win:ui-lock', false);
  // 等这一下点击走完再恢复自动判定，避免菜单项 click 还没触发就被打回穿透
  setTimeout(() => refreshHover(), 0);
}

/* 手动切换穿透：立刻落地，并锁 1 秒压住 40ms 轮询 / hover 的自动判决 */
function toggleManualPassthrough(holdMs) {
  // 判定"现在是哪种"要用心里的意图，而不是 ignoring：
  // 手指还停在按钮/菜单上时 ignoring 永远是 false，拿它取反就永远变成"开穿透"，
  // 于是同一个菜单项连点两次都像没反应。
  const current = (manualUntil > performance.now()) ? manualValue : ignoring;
  const next = !current;
  manualValue = next;
  manualUntil = performance.now() + (Number(holdMs) || MANUAL_HOLD_MS);
  setIgnore(next, true);                  // force：跳过抑制，立刻发 IPC
  console.info("[passthrough] 手动切换 → " + (next ? "穿透" : "可点") + "（锁定 " + MANUAL_HOLD_MS + "ms）");
}

/* 手动优先锁定（Manual Lock）：真正的"强制穿透"，不会过几秒被自动逻辑打回去。
   状态以主进程为准：这里先标记，主进程落完 setIgnoreMouseEvents(true) 后会回声确认。 */
function setManualPassthrough(on) {
  isManualPassthrough = !!on;
  if (isManualPassthrough) {
    draggingWindow = false;      // 清掉残留拖拽态，否则拖拽守卫会挡
    manualUntil = 0;             // 1 秒保护窗直接作废，避免两套锁打架
    ignoring = true;
  } else {
    lockHoverHit = false;
    manualValue = false;         // 解除后给 3 秒可点宽限，见 passthrough:manual 的注释
    manualUntil = performance.now() + 3000;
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
  const DRAG_ZONE = '#model-hit';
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
    const hadDragged = dragging;
    const wasMode = mode;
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
    // 窗口已经挪到别处了，旧的 hover 坐标作废，按松开时的位置重新判一次
    if (clientX != null && clientY != null) {
      const el = document.elementFromPoint(clientX, clientY);
      setIgnore(!(el && el.closest && el.closest(INTERACTIVE)));
    } else {
      setIgnore(true);
    }
    // 右键按下没动就松开 = 右键点一下 → 弹自定义菜单（Alt/拖拽区的左键没有菜单）
    if (!hadDragged && wasMode === 'right' && clientX != null && clientY != null) {
      showMenu(clientX, clientY);
    }
  };

  document.addEventListener(
    'mousedown',
    (ev) => {
      if (mode) return;                         // 已经在拖了
      if (ev.target && ev.target.closest && ev.target.closest('#pet-icon-dock')) return;
      // 穿透状态绝不启动身体拖动；自动命中模型时主进程会先临时放行事件。
      if (ignoring || isManualPassthrough || passthroughForced) return;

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
        setIgnore(false);                             // 先关穿透…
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

  // 点菜单外面 / 按 Esc 就把菜单收回
  document.addEventListener(
    'mousedown',
    (ev) => {
      if (menuEl && menuEl.classList.contains('is-open') && !menuEl.contains(ev.target)) hideMenu();
    },
    true
  );
  document.addEventListener('keydown', (ev) => { if (ev.key === 'Escape') hideMenu(); }, true);
  window.addEventListener('blur', hideMenu);

  // 拖拽时彻底压掉右键菜单；其余情况右键 = 自己弹菜单（系统菜单一律不要）
  document.addEventListener('contextmenu', (ev) => {
    ev.preventDefault();
    if (dragging || mode) return;           // 正在拖窗口：右键松开走 stop() 里的判断
    if (menuOpen) {
      // 同一次右键：mouseup 已经弹过菜单了，contextmenu 随后才来，别把它关掉
      if (performance.now() - menuOpenedAt < 400) return;
      hideMenu();
      return;
    }
    showMenu(ev.clientX, ev.clientY);        // showMenu 内部已强制解除穿透
  }, true);

  /* 中键快捷穿透：
     - 和右键菜单里的「🖱️ 切换鼠标穿透状态」是同一个动作：
         自动档（指着 UI 才可点）  ⇄  锁定可点（整窗都能点）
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
  bindHoverSwitch();
  bindWindowDrag();
});

ipcRenderer.on('passthrough:state', (_evt, on) => {
  // 主进程是唯一能真正改窗口穿透的地方，所以它的回声就是"当前真相"：
  // 两个方向都要同步，只同步 on=true 会让 ignoring 长期偏向 false，
  // 下一次手动切换就会被"状态没变"短路掉。
  ignoring = !!on;
});

// 手动穿透锁的真相（中键 / 右键菜单 / 托盘 / Ctrl+Shift+P 都会广播到这里）
ipcRenderer.on('passthrough:manual', (_evt, on) => {
  isManualPassthrough = !!on;
  if (isManualPassthrough) {
    ignoring = true;                  // 窗口现在是真的穿透
  } else {
    // 解除锁定后先给 3 秒"可点"宽限：否则光标刚好停在画布空白处，
    // 500ms 复核会立刻把窗口打回穿透，用户感觉"刚解开又点不到"。
    manualValue = false;
    manualUntil = performance.now() + 3000;
    refreshHover();
  }
  console.info('[passthrough] 锁状态同步 →', isManualPassthrough ? 'ON' : 'OFF');
  syncLockUI();
});

// 主进程说"光标已离开窗口/小锁例外结束"：清掉本地命中标记，下次回到锁上再重新申请
ipcRenderer.on('passthrough:lock-hover', (_evt, on) => {
  lockHoverHit = !!on;
});

// 右键菜单/托盘里的「切换鼠标穿透状态」：true = 锁定可点（整窗不穿透）
ipcRenderer.on('win:passthrough-state', (_evt, locked) => {
  inputLocked = !!locked;
  ipcRenderer.send('win:ui-lock', inputLocked);
  if (inputLocked) setIgnore(false, true);
  else refreshHover();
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
  setPassthrough: (on) => {
    // 走手动优先级：先锁 1 秒，再让 hover 逻辑接管，避免被下一拍轮询打回去
    manualValue = !!on;
    manualUntil = performance.now() + MANUAL_HOLD_MS;
    setIgnore(!!on, true);
  },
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
    ipcRenderer.send('win:ui-lock', inputLocked);   // 同步锁死主进程探针
    if (inputLocked) setIgnore(false, true);
    else refreshHover();
  },
  openExternal: (url) => ipcRenderer.send('shell:open-external', String(url || '')),
  // 主进程广播的"正在拖窗口"状态：true = 拖起来了（页面立刻哭），false = 松手了
  onCry: (cb) => {
    if (typeof cb !== 'function') return;
    ipcRenderer.on('pet:cry', (_evt, on) => {
      try { cb(!!on); } catch (e) { /* 页面自己的错自己吞 */ }
    });
  },
  // 新增：左上角图标拖拽窗口（即使大模式锁定时也生效）
  dragFromIconStart: (pos) => ipcRenderer.send('win:drag-from-icon-start', pos),
  dragFromIconMove: (pos) => ipcRenderer.send('win:drag-from-icon-move', pos),
  dragFromIconEnd: () => ipcRenderer.send('win:drag-from-icon-end'),
  // 新增：监听主进程的大模式变化
  onLargeModeChange: (cb) => {
    if (typeof cb !== 'function') return;
    ipcRenderer.on('win:large-mode', (_evt, on) => {
      try { cb(!!on); } catch (e) { /* 页面自己的错自己吞 */ }
    });
  },
});
