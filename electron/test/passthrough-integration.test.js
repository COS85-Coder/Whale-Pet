// 联调级单测：用假窗口复刻 main.js 的接线，跑一遍真机上的典型操作序列。
// 关注点：每次下发都带 forward:true、拖拽/菜单期间不会被自动判定打回穿透、
// 验收场景（边缘快速划动）不出现反复翻转。
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createPassthroughMachine, STATE } = require('../passthrough-state.js');

function makeClock() {
  let time = 0;
  let seq = 0;
  const timers = new Map();
  return {
    setTimeout(fn, ms) { seq += 1; timers.set(seq, { fn, at: time + (Number(ms) || 0) }); return seq; },
    clearTimeout(id) { timers.delete(id); },
    advance(ms) {
      const target = time + (Number(ms) || 0);
      for (;;) {
        let pick = null;
        timers.forEach((timer, id) => {
          if (timer.at > target) return;
          if (!pick || timer.at < pick.timer.at) pick = { id, timer };
        });
        if (!pick) break;
        timers.delete(pick.id);
        time = pick.timer.at;
        pick.timer.fn();
      }
      time = target;
    },
  };
}

// 假窗口：记录每次 setIgnoreMouseEvents 的 (ignore, forward)
function makeWindow() {
  return {
    ignore: true,
    calls: [],
    setIgnoreMouseEvents(ignore, opts) {
      this.ignore = !!ignore;
      this.calls.push({ ignore: !!ignore, forward: !!(opts && opts.forward) });
    },
    last() { return this.calls[this.calls.length - 1]; },
    flips() {              // 相邻两次下发里"翻转"了几次
      let n = 0;
      for (let i = 1; i < this.calls.length; i += 1) {
        if (this.calls[i].ignore !== this.calls[i - 1].ignore) n += 1;
      }
      return n;
    },
  };
}

function makeRig() {
  const clock = makeClock();
  const win = makeWindow();
  const machine = createPassthroughMachine({
    hysteresisMs: 180,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    apply: (ignore) => win.setIgnoreMouseEvents(ignore, { forward: true }),
  });
  return { clock, win, machine };
}

test('典型操作序列：进出 / 拖拽 / 右键菜单 / 边缘抖动', () => {
  const { clock, win, machine } = makeRig();

  // 0) 建窗时主进程已经设过 setIgnoreMouseEvents(true, {forward:true})，状态机不重复下发
  assert.equal(win.calls.length, 0);
  assert.equal(win.ignore, true);

  // 1) 光标进命中盒
  machine.enter();
  assert.equal(win.ignore, false);
  assert.equal(win.last().forward, true, '必须带 forward，否则穿透后收不到 mousemove');

  // 2) 在模型上按住拖动：drag hold
  machine.setHold('drag', STATE.INTERACTIVE);
  machine.leave();                       // 拖拽时窗口跟着光标跑，坐标会瞬间落到盒外
  clock.advance(500);
  assert.equal(win.ignore, false, '拖拽期间绝不能被滞回打回穿透');

  // 窗口跟着光标走 → 下一次 mousemove 又落回盒内
  machine.enter();

  // 3) 松手：释放 hold，光标仍在盒内 → 保持可点
  machine.setHold('drag', null);
  clock.advance(500);
  assert.equal(win.ignore, false);

  // 3b) 松手瞬间光标记录在盒外（手抖划过边缘）：给一个滞回宽限，不立刻"啪"地变穿透
  machine.setHold('drag', STATE.INTERACTIVE);
  machine.leave();
  machine.setHold('drag', null);
  assert.equal(win.ignore, false, '解除拖拽后不该瞬间变穿透');
  clock.advance(180);
  assert.equal(win.ignore, true);
  machine.enter();

  // 4) 右键弹菜单：menu hold 保证菜单点得动
  machine.setHold('menu', STATE.INTERACTIVE);
  clock.advance(1000);
  assert.equal(win.ignore, false);
  machine.setHold('menu', null);

  // 5) 验收场景：角色边缘快速划动 20 次，不能出现来回翻转
  const flipsBefore = win.flips();
  for (let i = 0; i < 20; i += 1) {
    machine.leave();
    clock.advance(40 + (i % 3) * 30);    // 40/70/100ms 都小于 180ms
    machine.enter();
    clock.advance(20);
  }
  assert.equal(win.flips(), flipsBefore, '边缘抖动不该产生任何翻转');
  assert.equal(win.ignore, false);

  // 6) 真正离开：180ms 后穿透
  machine.leave();
  clock.advance(180);
  assert.equal(win.ignore, true);

  // 7) 再回来：立刻可点
  machine.enter();
  assert.equal(win.ignore, false);

  // 8) 全程每一次下发都必须是 forward:true
  assert.ok(win.calls.every((c) => c.forward === true));
});