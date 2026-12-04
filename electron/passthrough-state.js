// 鼠标穿透状态机：命中盒 + 滞回
//
// 只做一件事：决定窗口"现在要不要吃鼠标"，以及什么时候反悔。
// 不 require electron，纯逻辑 —— 单测直接 require 它（见 test/passthrough-state.test.js）。
//
// 规则：
//   ① 光标进入命中盒 → 立刻可点（不穿透）
//   ② 光标离开命中盒 → 起一个 HYSTERESIS_MS 计时；计时内回来就取消；计时到 → 恢复穿透
//   ③ 任何"强制"来源（强制穿透 / 拖拽 / 右键菜单 / 输入锁 / 锁定可点 / 大模式）
//      都以 hold 登记，按 HOLD_PRIORITY 取最高优先级的那个说了算，滞回不参与
//   ④ destroy() 之后所有事件都是空操作，计时器一并清掉（不能留下会翻车的定时器）
'use strict';

const STATE = Object.freeze({
  IGNORING: 'ignoring',        // 穿透：点击落到桌面上
  INTERACTIVE: 'interactive',  // 可点：窗口自己吃鼠标
});

// 越靠前越优先。
//   lock   —— 强制穿透时左上角小锁仍可点（唯一例外）
//   force  —— 托盘/Ctrl+Shift+P 的"强制鼠标穿透"
//   stale  —— 渲染层心跳超时（页面挂了）：必须压过一切"可点"来源放回穿透，
//             否则一个再也画不出界面的窗口会把整块桌面锁死
//   drag   —— 拖拽窗口期间绝不能被打回穿透，否则事件链一断就拖丢
//   menu   —— 右键菜单弹出期间整窗可点，否则菜单点不动
//   ui     —— 设置面板/聊天输入等页面级输入锁
//   manual —— 托盘的"锁定窗口可点"
//   large  —— 全屏大模式（历史遗留 Hold，目前没有发起方）
//   nudge  —— 快捷键一次性推一把（1.2s 后交回自动判定）
const HOLD_PRIORITY = Object.freeze([
  'lock', 'force', 'stale', 'drag', 'menu', 'ui', 'manual', 'large', 'nudge',
]);

const DEFAULT_HYSTERESIS_MS = 180;

/**
 * @param {object} [options]
 * @param {number}   [options.hysteresisMs] 离开后的滞回时间
 * @param {Function} [options.apply]        (ignore:boolean) => void，真正去改窗口
 * @param {Function} [options.onStateChange](ignore:boolean) => void，状态真的变了才会回调
 * @param {Function} [options.setTimeout]   注入用（单测假时钟）
 * @param {Function} [options.clearTimeout] 注入用（单测假时钟）
 */
function createPassthroughMachine(options) {
  const opts = options || {};

  const hysteresisMs = Number.isFinite(opts.hysteresisMs)
    ? Math.max(0, opts.hysteresisMs)
    : DEFAULT_HYSTERESIS_MS;

  const apply = typeof opts.apply === 'function' ? opts.apply : function noop() {};
  const onStateChange = typeof opts.onStateChange === 'function' ? opts.onStateChange : null;
  const schedule = typeof opts.setTimeout === 'function'
    ? opts.setTimeout
    : function defaultSetTimeout(fn, ms) { return setTimeout(fn, ms); };
  const cancel = typeof opts.clearTimeout === 'function'
    ? opts.clearTimeout
    : function defaultClearTimeout(id) { clearTimeout(id); };

  const holds = new Map();        // name -> STATE
  const holdTimers = new Map();   // name -> 计时器 id（holdFor 用）

  let inside = false;             // 光标在不在命中盒里
  let ignoring = true;            // 当前窗口状态：默认穿透
  let leaveTimer = null;          // 离开后的滞回计时
  let destroyed = false;

  /** 当前生效的强制态（没有就是 null）。 */
  function activeHold() {
    for (let i = 0; i < HOLD_PRIORITY.length; i += 1) {
      const value = holds.get(HOLD_PRIORITY[i]);
      if (value === STATE.IGNORING || value === STATE.INTERACTIVE) return value;
    }
    // 不在优先级表里的名字也让它生效，免得将来加 hold 忘了改表就静默失效
    let fallback = null;
    holds.forEach((value) => {
      if (value === STATE.IGNORING || value === STATE.INTERACTIVE) fallback = value;
    });
    return fallback;
  }

  /** 按当前输入算出"应该穿透还是应该可点"。 */
  function targetIgnoring() {
    const hold = activeHold();
    if (hold) return hold === STATE.IGNORING;
    if (leaveTimer !== null) return false;   // 滞回窗口内先保持可点
    return !inside;
  }

  function clearLeaveTimer() {
    if (leaveTimer !== null) {
      cancel(leaveTimer);
      leaveTimer = null;
    }
  }

  /**
   * 把算出来的结果落地。
   * force=false 时"状态没变就不下发"，省掉一堆无意义的 IPC / Win32 调用；
   * force=true 用于强制态切换（此时窗口可能被别的路径改过，必须重发一次）。
   */
  function sync(force) {
    if (destroyed) return false;
    const next = targetIgnoring();
    if (!force && next === ignoring) return false;
    const changed = next !== ignoring;
    ignoring = next;
    try {
      apply(ignoring);
    } catch (err) {
      // 窗口已销毁之类的问题不该把状态机带崩
      if (typeof console !== 'undefined' && console.error) {
        console.error('[passthrough] apply 失败：', err && err.message);
      }
    }
    if (changed && onStateChange) {
      try { onStateChange(ignoring); } catch (err) { /* 回声失败不影响判定 */ }
    }
    return changed;
  }

  /** 光标进入命中盒：立刻可点。 */
  function enter() {
    if (destroyed) return;
    inside = true;
    clearLeaveTimer();
    sync(false);
  }

  /** 光标离开命中盒：起滞回计时，到点才放穿透。 */
  function leave() {
    if (destroyed) return;
    inside = false;
    if (activeHold()) {
      // 强制态下没有"滞回"这回事，等它自己解除时再按 inside 重算
      clearLeaveTimer();
      sync(false);
      return;
    }
    if (leaveTimer !== null) return;   // 已经在等，不重置计时
    if (ignoring) return;              // 本来就是穿透，没什么可等的
    leaveTimer = schedule(function onLeaveTimeout() {
      leaveTimer = null;
      sync(false);
    }, hysteresisMs);
  }

  /**
   * 登记/解除一个强制态。
   * @param {string} name  HOLD_PRIORITY 里的名字
   * @param {'ignoring'|'interactive'|'ignore'|null|undefined} value null = 解除
   */
  function setHold(name, value) {
    if (destroyed) return;
    const key = String(name || '');
    if (!key) return;
    const releasing = (value === null || value === undefined || value === false);
    if (releasing) {
      holds.delete(key);
    } else {
      holds.set(key, value === STATE.IGNORING || value === 'ignore' ? STATE.IGNORING : STATE.INTERACTIVE);
    }
    // 强制态一变，滞回计时作废：否则计时器稍后会把刚设好的状态打回去
    clearLeaveTimer();
    // 解除强制态时，如果光标记录停在盒外（拖拽/菜单期间常出现），
    // 给一个滞回宽限再放穿透 —— 否则松手那一瞬窗口会"啪"地一下变穿透，点什么都漏到桌面。
    if (releasing && !activeHold() && !inside && !ignoring) {
      leaveTimer = schedule(function onReleaseSettle() {
        leaveTimer = null;
        sync(false);
      }, hysteresisMs);
    }
    sync(true);
  }

  /** 临时强制 ms 毫秒后自动解除（快捷键"推一把"用）。 */
  function holdFor(name, value, ms) {
    if (destroyed) return;
    const key = String(name || '');
    if (!key) return;
    const prev = holdTimers.get(key);
    if (prev !== undefined) {
      cancel(prev);
      holdTimers.delete(key);
    }
    setHold(key, value);
    const wait = Number.isFinite(ms) ? Math.max(0, ms) : 0;
    const timer = schedule(function onHoldTimeout() {
      holdTimers.delete(key);
      setHold(key, null);
    }, wait);
    holdTimers.set(key, timer);
  }

  /** 销毁：清计时器，之后所有事件都当没听见。 */
  function destroy() {
    if (destroyed) return;
    destroyed = true;
    clearLeaveTimer();
    holdTimers.forEach((timer) => cancel(timer));
    holdTimers.clear();
    holds.clear();
  }

  function snapshot() {
    return {
      state: ignoring ? STATE.IGNORING : STATE.INTERACTIVE,
      ignoring,
      inside,
      hold: activeHold(),
      hysteresisMs,
      pendingLeave: leaveTimer !== null,
      destroyed,
    };
  }

  return {
    enter,
    leave,
    setHold,
    holdFor,
    destroy,
    snapshot,
    isIgnoring: () => ignoring,
    isInside: () => inside,
    state: () => (ignoring ? STATE.IGNORING : STATE.INTERACTIVE),
  };
}

module.exports = {
  createPassthroughMachine,
  STATE,
  HOLD_PRIORITY,
  DEFAULT_HYSTERESIS_MS,
};