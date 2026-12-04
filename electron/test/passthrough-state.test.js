// 状态机单测：进入 / 离开 / 边缘抖动 / 计时内返回 / 强制切换 / 连续切换 / 销毁 / 重复进入
// 跑法：cd electron && node --test test/
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createPassthroughMachine, STATE } = require('../passthrough-state.js');

// 假时钟：定时器只在 advance() 里按时间顺序触发，测试里不用等真实 180ms
function makeClock() {
  let time = 0;
  let seq = 0;
  const timers = new Map();
  return {
    setTimeout(fn, ms) {
      seq += 1;
      timers.set(seq, { fn, at: time + (Number(ms) || 0) });
      return seq;
    },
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
    pending: () => timers.size,
  };
}

function setup(extra) {
  const clock = makeClock();
  const calls = [];
  const changes = [];
  const machine = createPassthroughMachine(Object.assign({
    hysteresisMs: 180,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    apply: (ignore) => calls.push(ignore),
    onStateChange: (ignore) => changes.push(ignore),
  }, extra || {}));
  return { machine, clock, calls, changes };
}

test('① 进入命中盒：立刻可点，只下发一次', () => {
  const { machine, calls } = setup();
  assert.equal(machine.state(), STATE.IGNORING, '初始必须是穿透');

  machine.enter();
  assert.deepEqual(calls, [false]);
  assert.equal(machine.state(), STATE.INTERACTIVE);

  machine.leave();
  machine.enter();          // 再进一次，状态没变
  assert.deepEqual(calls, [false], '状态没变不该重复下发');
});

test('② 离开命中盒：180ms 之内一直是可点，到点才穿透', () => {
  const { machine, clock, calls } = setup();
  machine.enter();
  calls.length = 0;

  machine.leave();
  assert.equal(machine.state(), STATE.INTERACTIVE, '刚开始离开时不能立刻穿透');
  assert.equal(clock.pending(), 1, '应该起了一个滞回计时');

  clock.advance(179);
  assert.equal(machine.state(), STATE.INTERACTIVE);
  assert.deepEqual(calls, [], '179ms 还不该下发穿透');

  clock.advance(1);
  assert.equal(machine.state(), STATE.IGNORING);
  assert.deepEqual(calls, [true]);
});

test('③ 边缘快速抖动：不来回翻转，也不堆积计时器', () => {
  const { machine, clock, calls } = setup();
  machine.enter();
  const baseline = calls.length;

  for (let i = 0; i < 8; i += 1) {
    machine.leave();
    clock.advance(60);       // 没到 180ms 就回来
    machine.enter();
    clock.advance(40);
  }

  assert.equal(calls.length, baseline, '抖动期间一次都不该下发穿透');
  assert.equal(machine.state(), STATE.INTERACTIVE);
  assert.equal(clock.pending(), 0, '不该留下待触发的计时器');

  // 真正离开之后，滞回仍然按 180ms 生效
  machine.leave();
  clock.advance(180);
  assert.equal(machine.state(), STATE.IGNORING);
});

test('④ 计时内返回：取消计时，之后也不会被旧计时打回穿透', () => {
  const { machine, clock, calls } = setup();
  machine.enter();
  machine.leave();
  clock.advance(100);
  machine.enter();

  assert.deepEqual(calls, [false], '返回之后不该再有任何穿透下发');
  assert.equal(clock.pending(), 0, '旧计时必须被取消');

  clock.advance(5000);
  assert.equal(machine.state(), STATE.INTERACTIVE);
  assert.deepEqual(calls, [false]);
});

test('⑤ 强制切换：强制态压住 hover，解除后按光标真实位置重算', () => {
  const { machine, calls } = setup();
  machine.enter();
  calls.length = 0;

  machine.setHold('force', STATE.IGNORING);
  assert.deepEqual(calls, [true], '强制穿透要立刻生效');
  assert.equal(machine.state(), STATE.IGNORING);

  machine.enter();                       // 光标还在命中盒里也没用
  assert.equal(machine.state(), STATE.IGNORING);

  machine.setHold('force', null);
  assert.deepEqual(calls, [true, false], '解除后光标还在盒内 → 直接回到可点');
  assert.equal(machine.state(), STATE.INTERACTIVE);
});

test('⑥ 连续切换：多次强制开/关不留尾巴，之后滞回照常工作', () => {
  const { machine, clock, calls } = setup();
  machine.enter();
  calls.length = 0;

  for (let i = 0; i < 5; i += 1) {
    machine.setHold('drag', STATE.INTERACTIVE);
    machine.setHold('drag', null);
  }
  assert.equal(clock.pending(), 0, '连续切换不许留下计时器');
  assert.equal(machine.state(), STATE.INTERACTIVE);

  // 切换完再离开：滞回必须照常，不能被前面残留的强制态吃掉
  machine.leave();
  clock.advance(180);
  assert.equal(machine.state(), STATE.IGNORING);
  assert.equal(calls[calls.length - 1], true);
});

test('⑦ 销毁：清掉计时器，之后所有事件都是空操作', () => {
  const { machine, clock, calls } = setup();
  machine.enter();
  machine.leave();                 // 留下一个待触发的滞回计时
  assert.equal(clock.pending(), 1);

  machine.destroy();
  assert.equal(clock.pending(), 0, '销毁必须清掉滞回计时');

  calls.length = 0;
  clock.advance(1000);
  machine.enter();
  machine.leave();
  machine.setHold('force', STATE.IGNORING);

  assert.deepEqual(calls, [], '销毁后不该再驱动窗口');
  assert.equal(machine.snapshot().destroyed, true);
});

test('⑧ 重复进入：幂等，不重复下发、不改变状态', () => {
  const { machine, clock, calls } = setup();
  machine.enter();
  machine.enter();
  machine.enter();

  assert.deepEqual(calls, [false]);
  assert.equal(clock.pending(), 0);
  assert.equal(machine.snapshot().inside, true);
  assert.equal(machine.state(), STATE.INTERACTIVE);
});