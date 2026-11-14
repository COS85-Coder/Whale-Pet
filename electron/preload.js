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
  '#live2d-container, #live2d-container canvas,' +
  '.electron-close, .chat-close, .chat-fab,' +
  '.action-dock, .action-btn, .pet-menu, .pet-menu-item,' +
  '.stat-panel, .pet-drag-zone, .expr-dock, .expr-chip, .expr-clear';

let ignoring = true;        // 主进程初始就是"穿透"
let passthroughLocked = false;   // 托盘强制穿透时，hover 不再自动改
let draggingWindow = false;      // 拖拽窗口期间，谁都别把穿透打开
let altHeld = false;             // 按住 Alt：整窗临时变成可拖拽区（不再穿透）
let refreshHover = function () {};

function setIgnore(next) {
  if (passthroughLocked) return;
  if (draggingWindow && next === true) return;   // 拖拽中绝不允许被打回穿透
  if (next === ignoring) return;
  ignoring = next;
  ipcRenderer.send('win:ignore', next);
}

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
  `;
  document.head.appendChild(style);

  const close = document.createElement('div');
  close.className = 'electron-close';
  close.title = '退出鲸娘桌宠（也可以右键托盘图标）';
  close.textContent = '✕';
  close.addEventListener('click', () => ipcRenderer.send('win:quit'));
  document.body.appendChild(close);
}

function bindHoverSwitch() {
  // mousemove 能被穿透到页面（主进程用了 forward: true），
  // 所以我们能实时知道"鼠标现在是不是指着可点的东西"：
  //   指着聊天框 / 拖拽条 → 关掉穿透，让点击和拖拽落在页面上
  //   指着空白/模型/桌面   → 打开穿透，点击穿过去
  let last = { x: -1, y: -1 };
  let dragging = false;             // 正在拖窗口时绝不能被改回"穿透"

  function evaluate() {
    if (passthroughLocked || dragging) return;
    if (altHeld) { setIgnore(false); return; }     // 按住 Alt = 整窗可拖，别再穿透
    if (last.x < 0 || last.y < 0) { setIgnore(true); return; }
    const el = document.elementFromPoint(last.x, last.y);
    const hit = !!(el && el.closest && el.closest(INTERACTIVE));
    setIgnore(!hit);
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
    if (passthroughLocked || dragging) return;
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
      evaluate();
      if (ev.target && ev.target.closest && ev.target.closest('#live2d-container')) {
        setIgnore(false);
      }
    },
    true
  );

  const endDrag = () => { dragging = false; evaluate(); };
  window.addEventListener('pointerup', endDrag, true);
  window.addEventListener('pointercancel', endDrag, true);
  window.addEventListener('blur', () => { dragging = false; });

  // 兜底：鼠标不动、但窗口自己移动过（拖拽/切屏）时状态会残留，
  // 每 500ms 用最后的坐标复核一次，保证"指哪打哪"
  setInterval(evaluate, 500);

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

function buildMenu() {
  const menu = document.createElement('div');
  menu.className = 'pet-menu';

  const rows = [
    ['in', '放大 10%', '▲'],
    ['out', '缩小 10%', '▼'],
    ['reset', '恢复默认大小', '⟲'],
  ];
  rows.forEach(([action, label, icon]) => {
    const it = document.createElement('div');
    it.className = 'pet-menu-item';
    it.innerHTML = '<span>' + label + '</span><span class="k">' + icon + '</span>';
    it.addEventListener('click', (ev) => {
      ev.stopPropagation();
      window.postMessage({ source: 'pet-shell', type: 'zoom', action: action }, '*');
      hideMenu();
    });
    menu.appendChild(it);
  });

  const sep1 = document.createElement('div');
  sep1.className = 'pet-menu-sep';
  menu.appendChild(sep1);

  const dock = document.createElement('div');
  dock.className = 'pet-menu-item';
  dock.innerHTML = '<span>动作面板</span><span class="k">◆</span>';
  dock.addEventListener('click', (ev) => {
    ev.stopPropagation();
    window.postMessage({ source: 'pet-shell', type: 'dock', action: 'open' }, '*');
    hideMenu();
  });
  menu.appendChild(dock);

  const sep2 = document.createElement('div');
  sep2.className = 'pet-menu-sep';
  menu.appendChild(sep2);

  const quit = document.createElement('div');
  quit.className = 'pet-menu-item';
  quit.innerHTML = '<span>退出桌宠</span><span class="k">✕</span>';
  quit.addEventListener('click', (ev) => {
    ev.stopPropagation();
    ipcRenderer.send('win:quit');
  });
  menu.appendChild(quit);

  document.body.appendChild(menu);
  return menu;
}

function showMenu(x, y) {
  if (!menuEl) menuEl = buildMenu();
  menuEl.classList.add('is-open');
  const w = 150;
  const h = menuEl.offsetHeight || 190;
  menuEl.style.left = Math.max(6, Math.min(x, window.innerWidth - w - 6)) + 'px';
  menuEl.style.top = Math.max(6, Math.min(y, window.innerHeight - h - 6)) + 'px';
}

function hideMenu() {
  if (menuEl) menuEl.classList.remove('is-open');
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
  const DRAG_ZONE = '#live2d-container, .stat-panel, .pet-drag-zone';
  const NO_DRAG_IN_ZONE = 'button, input, textarea, select, a, .stat-track, .chat-fab';

  let mode = null;                   // 'right' | 'alt' | 'zone'
  let dragging = false;              // 真的在拖
  let start = { x: 0, y: 0 };
  let raf = 0;
  let pending = null;

  const flush = () => {
    raf = 0;
    if (pending) {
      ipcRenderer.send('win:drag-move', pending);
      pending = null;
    }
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
      ipcRenderer.send('win:drag-end');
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
      if (passthroughLocked) return;            // 托盘锁了穿透就别掺和
      if (mode) return;                         // 已经在拖了

      // ① 右键：拖窗口，没拖动则弹菜单
      if (ev.button === 2 && !isTextTarget(ev.target)) {
        mode = 'right';
        dragging = false;
        start = { x: ev.screenX, y: ev.screenY };
        ev.preventDefault();                    // 别弹默认上下文菜单
        return;
      }

      // ②③ 左键 +（按住 Alt 或按在拖拽区）
      if (ev.button !== 0) return;
      const zoneHit = !!(ev.target && ev.target.closest && ev.target.closest(DRAG_ZONE));
      if (!ev.altKey && !zoneHit) return;
      // 拖拽区里的按钮/轨道/输入框照常工作，不抢它们的点击
      if (ev.target && ev.target.closest && ev.target.closest(NO_DRAG_IN_ZONE)) return;

      mode = ev.altKey ? 'alt' : 'zone';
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
        const threshold = 5;   // 5px 以内算"点一下"，超过才算拖窗口 —— 免得点按钮时把宠物甩飞
        if (Math.abs(dx) < threshold && Math.abs(dy) < threshold) return;
        dragging = true;
        draggingWindow = true;
        setIgnore(false);                             // 先关穿透…
        ipcRenderer.send('win:drag-start', { screenX: start.x, screenY: start.y });
        // 通知页面：开始拖了 → 页面那边立刻让模型哭、停 Idle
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

  // 拖拽时彻底压掉右键菜单
  document.addEventListener('contextmenu', (ev) => {
    if (dragging || mode) ev.preventDefault();
  }, true);
}

window.addEventListener('DOMContentLoaded', () => {
  injectChrome();
  bindHoverSwitch();
  bindWindowDrag();
});

ipcRenderer.on('passthrough:state', (_evt, on) => {
  passthroughLocked = !!on;
  ignoring = !!on;
});

contextBridge.exposeInMainWorld('petDesktop', {
  isElectron: true,
  quit: () => ipcRenderer.send('win:quit'),
  hide: () => ipcRenderer.send('win:hide'),
  setPassthrough: (on) => {
    passthroughLocked = !!on;
    ipcRenderer.send('win:ignore', !!on);
  },
  setAlwaysOnTop: (on) => ipcRenderer.send('win:always-on-top', !!on),
  // 一键变身时把窗口调高一点（大鲸鱼太占地方）：主进程负责夹到屏幕内
  setWindowHeight: (h) => ipcRenderer.send('win:set-height', Number(h) || 0),
  // 主进程广播的"正在拖窗口"状态：true = 拖起来了（页面立刻哭），false = 松手了
  onCry: (cb) => {
    if (typeof cb !== 'function') return;
    ipcRenderer.on('pet:cry', (_evt, on) => {
      try { cb(!!on); } catch (e) { /* 页面自己的错自己吞 */ }
    });
  },
});
