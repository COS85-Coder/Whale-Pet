// 鼠标穿透「多矩形 + 滞回」的全部可调参数 —— 集中在这一个文件。
//
// 真机调参只改这里，不用碰 main.js / preload.js：
//   · 边缘划动还抖   → HYSTERESIS_MS 调大（240 / 300）
//   · 离开后有点"粘" → HYSTERESIS_MS 调小（120）
//   · 某个控件点不到 → 给它加 js-interactive 类（首选），或塞进 EXTRA_SELECTORS 兜底
//   · 心跳超时太灵敏 → RECT_STALE_MS 调大
'use strict';

module.exports = {
  // 滞回时间：鼠标离开所有可点矩形后，等这么久才切回穿透（毫秒）。
  HYSTERESIS_MS: 180,

  // 命中盒：主可点区域，相对窗口内容区的比例，底边对齐（桌宠站在窗口底部）。
  // 只做几何判定，不读像素 alpha。
  HITBOX: {
    widthRatio: 0.70,
    heightRatio: 0.85,
    alignBottom: true,
    alignCenterX: true,
  },

  // 页面控件只要带这个类，就自动算一块可点矩形（聊天面板、关闭键、工具栏、
  // 喂饭、设置面板、左上工具组……）。加控件时给它加类即可，不用改这里。
  INTERACTIVE_CLASS: 'js-interactive',

  // 渲染层重发矩形列表的周期（毫秒）。主进程只认最新一次。
  RECT_HEARTBEAT_MS: 100,

  // 超过这么久没收到矩形列表 = 渲染层挂了，主进程立刻把窗口放回穿透，
  // 免得渲染层崩掉之后整块桌面被一个不可见的窗口挡住点不动。
  RECT_STALE_MS: 500,

  // 老兜底：命中盒之外、但没来得及打 js-interactive 的容器。
  // 不再是主要依据，新控件请优先用 js-interactive。
  EXTRA_SELECTORS: ['#pet-icon-dock', '.electron-close', '.chat-fab', '#pet-bottom button'],

  // 渲染层命中盒元素的 id（由 preload 注入）
  HITBOX_ID: 'pet-hitbox',
};