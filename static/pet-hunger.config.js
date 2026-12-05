/* ============================================================================
   饥饿感配置（阈值 / 气泡频率 / 文案，全在这里改，保存后刷新网页即生效）

   设计约定：
   · 不显示数字进度条。饿了只用「气泡 + 表情 + 待机动作频率 + 摸头反应」表达。
   · 饥饿值 0~100，越高越饿（后端 state_manager 里 hunger 向 100 逼近）。
   · tiers 从高到低匹配，min 是这一档的下限（含等号）。
   ========================================================================== */
window.PET_HUNGER_CONFIG = {
  /* ---------- 三档阈值 ---------- */
  tiers: [
    { key: "starving", min: 80, label: "很饿" },
    { key: "peckish",  min: 60, label: "有点饿" },
    { key: "normal",   min: 0,  label: "正常" }
  ],

  /* ---------- 讨饭气泡 ----------
     gapMs   ：两条气泡之间的间隔区间（毫秒，区间内随机）
     emotion ：调 petPlayEmotion 用的情绪键（happy/excited/shy/neutral/sad/angry/hungry/sleepy）
     expression：情绪播不出来时的兜底表情名（必须是模型 Expressions 里的 Name）
     lines   ：随机挑一句 */
  begging: {
    peckish: {
      gapMs: [75000, 150000],
      emotion: "sad",            // 委屈脸
      expression: "悲伤",
      holdMs: 6000,
      lines: [
        "肚子……好像有点叫了。",
        "主人，我是不是该吃饭了？",
        "那个……有吃的吗（小声）",
        "（捂着肚子偷偷看你）"
      ]
    },
    starving: {
      gapMs: [25000, 50000],
      emotion: "sleepy",         // 饿到没力气，眼神发直
      expression: "闭眼口水",
      holdMs: 7000,
      lines: [
        "饿……好饿……",
        "主人你再不喂我，我就要啃桌子了。",
        "（饿得趴下了，抬眼看你）",
        "饭……饭……",
        "我真的要饿扁了。"
      ]
    }
  },

  /* ---------- 待机小动作 ----------
     gapScale：间隔倍率，越大越少动
     chance  ：每次到点时真动的概率 */
  idle: {
    normal:   { gapScale: 1.0, chance: 0.65 },
    peckish:  { gapScale: 1.4, chance: 0.5 },
    starving: { gapScale: 2.6, chance: 0.25 }
  },

  /* ---------- 摸摸头反应 ----------
     scale      ：反馈强度 0~1，越小越敷衍（<0.5 时连 Tap 动作都不播）
     expression ：这时换成什么表情（""=保持原样） */
  pet: {
    normal:   { scale: 1.0, expression: "开心" },
    peckish:  { scale: 0.75, expression: "开心" },
    starving: { scale: 0.3,  expression: "悲伤" }
  },

  /* ---------- 喂饭 ----------
     lines   ：被喂饱的反应台词（随机一句，走头顶气泡）
     resetTo ：喂饭瞬间先把饥饿值压到这个值（乐观 UI，不等后端返回）
     quietMs ：喂完之后这段静默期不讨饭、不弹进档提示 */
  feed: {
    resetTo: 0,
    quietMs: 90000,
    /* 喂饭失败时的提示（乐观更新要回退，不然会一直以为吃饱了） */
    failLine: "没喂上，再试一次",
    failHoldMs: 5000,
    lines: [
      "啊呜——吃饱啦！",
      "谢谢主人，我活过来了。",
      "嗯！这下有力气了。"
    ]
  },

  /* ---------- 刚进档时的一句提示（留空字符串就不说） ---------- */
  enterLine: {
    peckish: "（肚子轻轻叫了一声）",
    starving: "（饿得眼前发黑）"
  }
};