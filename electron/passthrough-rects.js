// 可交互矩形集合：渲染层上报的一组「窗口坐标矩形」，主进程拿它判定鼠标能不能点到。
//
// 为什么不再用「选择器 + elementFromPoint」：可点区域是多个离散控件
// （命中盒 / 聊天面板 / 关闭键 / 工具栏 / 喂饭 / 设置面板 / 左上工具组），
// 逐个数选择器永远会漏；改成渲染层把所有该可点的元素自己量成矩形报上来，
// 主进程只做一次「点是否落在任一矩形里」的判断，不再关心页面结构。
//
// 纯逻辑，不 require electron —— 单测直接 require（test/passthrough-rects.test.js）。
'use strict';

const MAX_RECTS = 96;   // 一屏控件不会有这么多，超过只可能是页面出问题，截断防止 IPC 撑爆

/** 把渲染层来的各种写法归一成一个 {x,y,w,h}；不可用的返回 null。 */
function toRect(raw) {
  if (!raw) return null;
  let x; let y; let w; let h;
  if (Array.isArray(raw)) {
    [x, y, w, h] = raw;
  } else if (raw.w !== undefined || raw.x !== undefined) {
    x = raw.x; y = raw.y; w = raw.w; h = raw.h;
  } else {
    x = raw.left; y = raw.top; w = raw.width; h = raw.height;
  }
  x = Number(x); y = Number(y); w = Number(w); h = Number(h);
  if (!Number.isFinite(x) || !Number.isFinite(y) || !Number.isFinite(w) || !Number.isFinite(h)) return null;
  // 1px 以内的碎片是 display:none / 折叠容器量出来的，丢掉，否则会造出一堆假命中点
  if (w <= 1 || h <= 1) return null;
  return { x: Math.round(x), y: Math.round(y), w: Math.round(w), h: Math.round(h) };
}

function normalizeRects(list) {
  if (!Array.isArray(list)) return [];
  const out = [];
  for (let i = 0; i < list.length && out.length < MAX_RECTS; i += 1) {
    const r = toRect(list[i]);
    if (r) out.push(r);
  }
  return out;
}

/** 点是否落在任一矩形内（含边界）。 */
function containsPoint(rects, x, y) {
  if (!Array.isArray(rects) || !rects.length) return false;
  const px = Number(x); const py = Number(y);
  if (!Number.isFinite(px) || !Number.isFinite(py)) return false;
  for (let i = 0; i < rects.length; i += 1) {
    const r = rects[i];
    if (px >= r.x && px <= r.x + r.w && py >= r.y && py <= r.y + r.h) return true;
  }
  return false;
}

/**
 * 带心跳超时的矩形注册表。
 *   setRects()  —— 收到一次心跳（空数组也算心跳：渲染层活着，只是没有可点区域）
 *   contains()  —— 点判定
 *   isStale()   —— 距上次心跳是否超时（渲染层崩了 → 主进程据此强制穿透）
 */
function createRectRegistry(options) {
  const opts = options || {};
  const staleMs = Number.isFinite(opts.staleMs) ? Math.max(0, opts.staleMs) : 500;
  const now = typeof opts.now === 'function' ? opts.now : Date.now;

  let rects = [];
  let lastAt = null;   // null = 还没收到过任何心跳（用 null 而不是 0：假时钟从 0 开始时 0 是合法时间戳）

  return {
    setRects(list) {
      rects = normalizeRects(list);
      lastAt = now();
      return rects.length;
    },
    clear() {
      rects = [];
      lastAt = null;
    },
    contains(x, y) {
      return containsPoint(rects, x, y);
    },
    /** 还没收到过心跳时返回 false：页面可能只是在加载，不能当成"已经挂了"。 */
    isStale(at) {
      if (lastAt === null) return false;
      const t = Number.isFinite(at) ? at : now();
      return (t - lastAt) > staleMs;
    },
    lastAt: () => lastAt,
    size: () => rects.length,
    rects: () => rects.slice(),
    staleMs: () => staleMs,
  };
}

module.exports = {
  MAX_RECTS,
  toRect,
  normalizeRects,
  containsPoint,
  createRectRegistry,
};