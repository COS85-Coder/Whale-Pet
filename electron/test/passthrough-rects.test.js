// 多矩形判定 + 心跳超时的单测。
// 覆盖：单矩形 / 多矩形 / 矩形重叠 / 列表变空 / 心跳超时 / 恢复 /
//       非法矩形过滤 / 心跳超时后窗口真的被放回穿透（行为级）。
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createRectRegistry, normalizeRects, containsPoint } = require('../passthrough-rects.js');
const { createPassthroughMachine, STATE } = require('../passthrough-state.js');

function makeClock() {
  let time = 0;
  let seq = 0;
  const timers = new Map();
  return {
    now: () => time,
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

const BOX = { x: 100, y: 200, w: 300, h: 400 };          // 100..400 / 200..600
const PANEL = { x: 0, y: 700, w: 460, h: 100 };          // 底部聊天面板
const CLOSE = { x: 424, y: 8, w: 26, h: 26 };            // 右上角 ✕

test('① 单矩形：内 / 外 / 边界', () => {
  const reg = createRectRegistry({ staleMs: 500, now: () => 0 });
  reg.setRects([BOX]);
  assert.equal(reg.size(), 1);
  assert.equal(reg.contains(250, 400), true, '矩形正中应命中');
  assert.equal(reg.contains(99, 400), false, '左侧外应不命中');
  assert.equal(reg.contains(401, 400), false, '右侧外应不命中');
  assert.equal(reg.contains(100, 200), true, '左上角（含边界）应命中');
  assert.equal(reg.contains(400, 600), true, '右下角（含边界）应命中');
});

test('② 多矩形：命中任意一个即可，全不中才穿透', () => {
  const reg = createRectRegistry({ staleMs: 500, now: () => 0 });
  reg.setRects([BOX, PANEL, CLOSE]);
  assert.equal(reg.size(), 3);
  assert.equal(reg.contains(230, 750), true, '落在聊天面板');
  assert.equal(reg.contains(437, 21), true, '落在 ✕ 关闭键');
  assert.equal(reg.contains(250, 400), true, '落在主命中盒');
  assert.equal(reg.contains(50, 50), false, '三块都不在 → 穿透');
  assert.equal(reg.contains(230, 900), false, '面板下方（窗口外）不算命中');
});

test('③ 矩形重叠：重叠不改变结论，任一处命中即可', () => {
  const a = { x: 0, y: 0, w: 200, h: 200 };
  const b = { x: 100, y: 100, w: 200, h: 200 };
  const reg = createRectRegistry({ staleMs: 500, now: () => 0 });
  reg.setRects([a, b]);
  assert.equal(reg.contains(150, 150), true, '重叠区应命中');
  assert.equal(reg.contains(50, 50), true, '只在 A 内');
  assert.equal(reg.contains(250, 250), true, '只在 B 内');
  assert.equal(reg.contains(250, 50), false, '两个都不在（A 右侧且 B 上方）');
  // 直接查纯函数，确认重叠不会被算成两次/去重出问题
  assert.equal(containsPoint([a, b], 150, 150), true);
});

test('④ 列表变空：没有任何可点区域，但仍算一次有效心跳', () => {
  const clock = makeClock();
  const reg = createRectRegistry({ staleMs: 500, now: clock.now });
  reg.setRects([BOX]);
  assert.equal(reg.contains(250, 400), true);
  reg.setRects([]);                                  // 页面把面板全收起了
  assert.equal(reg.size(), 0);
  assert.equal(reg.contains(250, 400), false, '空列表 → 一律不命中');
  clock.advance(400);
  assert.equal(reg.isStale(clock.now()), false, '空列表也是心跳，不能判成"渲染层挂了"');
});

test('⑤ 心跳超时：超过 500ms 没收到列表 → stale', () => {
  const clock = makeClock();
  const reg = createRectRegistry({ staleMs: 500, now: clock.now });
  reg.setRects([BOX]);
  clock.advance(400);
  assert.equal(reg.isStale(clock.now()), false, '400ms 还不算超时');
  clock.advance(101);
  assert.equal(reg.isStale(clock.now()), true, '501ms 应判超时');
});

test('⑥ 恢复：心跳回来后 stale 立刻解除，矩形照旧生效', () => {
  const clock = makeClock();
  const reg = createRectRegistry({ staleMs: 500, now: clock.now });
  reg.setRects([BOX]);
  clock.advance(900);
  assert.equal(reg.isStale(clock.now()), true);
  reg.setRects([BOX, PANEL]);                        // 心跳回来
  assert.equal(reg.isStale(clock.now()), false, '收到新列表应立即解除超时');
  assert.equal(reg.contains(230, 750), true, '新列表马上生效');
});

test('⑦ 非法矩形：NaN / 0 尺寸 / 1px 碎片全部丢掉', () => {
  const dirty = [
    { x: NaN, y: 0, w: 10, h: 10 },
    { x: 0, y: 0, w: 0, h: 0 },
    { x: 0, y: 0, w: 1, h: 1 },
    null,
    undefined,
    'nope',
    { left: 10, top: 10, width: 100, height: 100 },   // DOMRect 写法也要认
    [200, 200, 50, 50],                               // 数组写法也要认
  ];
  const clean = normalizeRects(dirty);
  assert.equal(clean.length, 2, '只应留下 DOMRect 和数组那两条');
  assert.deepEqual(clean[0], { x: 10, y: 10, w: 100, h: 100 });
  assert.deepEqual(clean[1], { x: 200, y: 200, w: 50, h: 50 });
});

test('⑧ 行为级：心跳超时把窗口放回穿透（压过 ui hold），心跳回来后恢复可点', () => {
  const clock = makeClock();
  const applied = [];
  const machine = createPassthroughMachine({
    hysteresisMs: 180,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    apply: (ignore) => applied.push(ignore),
  });
  const reg = createRectRegistry({ staleMs: 500, now: clock.now });

  // 复刻 main.js 的接线
  let stale = false;
  let last = { x: -1, y: -1 };
  const syncStale = () => {
    const s = reg.isStale(clock.now());
    if (s === stale) return;
    stale = s;
    machine.setHold('stale', s ? STATE.IGNORING : null);
  };
  const pointer = (x, y) => {
    last = { x, y };
    if (stale) return;
    if (reg.contains(x, y)) machine.enter(); else machine.leave();
  };
  const rects = (list) => { reg.setRects(list); syncStale(); if (last.x >= 0) pointer(last.x, last.y); };

  rects([BOX]);
  pointer(250, 400);
  assert.equal(machine.isIgnoring(), false, '光标在命中盒里 → 可点');

  // 设置面板打开（ui hold），再让渲染层"死掉"
  machine.setHold('ui', STATE.INTERACTIVE);
  assert.equal(machine.isIgnoring(), false);
  clock.advance(600);
  syncStale();                                   // 看门狗触发
  assert.equal(stale, true);
  assert.equal(machine.isIgnoring(), true, '心跳超时必须压过 ui hold，把桌面还回去');

  // 失联期间的坐标不再被采信
  pointer(250, 400);
  assert.equal(machine.isIgnoring(), true, '失联时旧坐标不许解锁');

  // 心跳恢复
  rects([BOX]);
  assert.equal(stale, false);
  assert.equal(machine.isIgnoring(), false, '恢复后 stale 解除，按 ui hold（可点）算');
  machine.setHold('ui', null);
  assert.equal(machine.isIgnoring(), false, 'ui 解除后按矩形判定 → 光标在盒内，仍可点');
});