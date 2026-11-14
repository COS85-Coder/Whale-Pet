#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
state_manager.py —— 桌宠情绪状态机（第一步）

设计要点
--------
1. 双轨制：5 个连续数值（0~100）存在 SQLite 里，负责"随时间缓慢变化"；
   离散情绪标签（happy/angry/hungry...）留给第二步由数值推导，再映射到 VTS 热键。
2. 数值分两类：
   - 瞬时型 valence / arousal / dominance：回来得快，没有刺激就向 0（中性）平复；
   - 慢变型 hunger / affection：hunger 随时间**上涨**（越来越饿），
     affection 以 50 为基线双向回落（既不会一直掉，也不会一直涨）。
3. 衰减用**指数衰减**而不是线性加减：
       value' = baseline + (value - baseline) * exp(-dt / tau)
   好处是帧率/调用频率无关、可叠加、离线再久也不会越界，
   而不是"每次读状态减 0.01"那种跟调用次数挂钩的写法。
4. 所有时间参数都写成常量，方便你后面按手感调。

注意：本文件不涉及任何网络与真实账号，测试只用临时数据库。
"""
from __future__ import annotations


import math
import os
import sqlite3
import time
from contextlib import closing
from typing import Any

# affection_label 从这里再导出，方便只 import state_manager 的调用方
from descriptors import affection_label, state_sentence  # noqa: F401

# --------------------------------------------------------------------------- #
# 配置区
# --------------------------------------------------------------------------- #

# 数据库默认放在脚本同目录；可用环境变量 PET_STATE_DB 覆盖
# 注意：.env 里写成 PET_STATE_DB=（空值）时，os.environ 会拿到空字符串，
# 而 sqlite3.connect("") 会开一个临时库 —— 表现为莫名其妙的 "no such table: pet_state"。
# 所以这里必须用 or 兜底，不能只依赖 get() 的默认值。
_DEFAULT_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pet_state.db")
DB_PATH = (os.environ.get("PET_STATE_DB") or "").strip() or _DEFAULT_DB_PATH

# 各属性的合法区间。注意 valence 是唯一允许负值的属性：
# 负数 = 生气 / 委屈 / 吃醋，正数 = 开心。傲娇人设必须有负面空间。
RANGES: dict[str, tuple[float, float]] = {
    "valence": (-100.0, 100.0),
    "arousal": (0.0, 100.0),
    "dominance": (0.0, 100.0),
    "hunger": (0.0, 100.0),
    "affection": (0.0, 100.0),
}

# 初始化值：valence/arousal/dominance 从"中性"起步，饥饿度与好感度按需求给 50
DEFAULTS: dict[str, float] = {
    "valence": 0.0,     # 效价：-100 气炸/委屈到极点 … 0 平静 … +100 开心到飞起
    "arousal": 0.0,     # 唤醒度：0 昏昏欲睡 … 100 亢奋
    "dominance": 0.0,   # 支配感：0 怂 … 100 强势
    "hunger": 50.0,     # 饥饿度：0 撑 … 100 饿死
    "affection": 50.0,  # 好感度：0 讨厌 … 100 依恋
}

# 回落基线：数值随时间去哪儿
BASELINE: dict[str, float] = {
    "valence": 0.0,
    "arousal": 0.0,
    "dominance": 0.0,
    "hunger": 100.0,    # 饿肚子是"向 100 逼近"
    "affection": 50.0,  # 好感度向中性 50 回落
}

# 时间常数 tau（秒）：经过 tau 秒，与基线的差距缩小到约 37%
# 想调手感就改这里，不用动逻辑
TAU: dict[str, float] = {
    "valence": 30 * 60,        # 30 分钟：小情绪半小时就淡了
    "arousal": 15 * 60,        # 15 分钟：兴奋退得更快
    "dominance": 40 * 60,
    "hunger": 4 * 3600,        # 4 小时：醒来/喂食后大约半天开始明显饿
    "affection": 3 * 24 * 3600,  # 3 天：好感度是很慢的变量
}

# 互动事件 -> 各数值增量
# 说明：chat 只给很小的加成（防止刷屏涨好感），praise/scold 才是大起大落
INTERACTIONS: dict[str, dict[str, float]] = {
    "chat":    {"affection": +1.5, "valence": +2.0, "arousal": +1.0, "hunger": +0.3},
    "praise":  {"affection": +3.0, "valence": +8.0, "dominance": +2.0},
    "scold":   {"affection": -2.5, "valence": -8.0, "dominance": -4.0, "arousal": +6.0},
    "feed":    {"hunger": -25.0, "affection": +3.0, "valence": +6.0},
    "play":    {"valence": +10.0, "arousal": +12.0, "affection": +2.0,
                "hunger": +3.0, "dominance": +3.0},
    "ignore":  {"affection": -1.0, "valence": -2.0},
}

# --------------------------------------------------------------------------- #
# 纯函数：衰减与截断（不碰数据库，方便单测）
# --------------------------------------------------------------------------- #

def clamp(key: str, value: float) -> float:
    """按属性自己的区间截断（valence 是 -100~100，其余 0~100）。"""
    low, high = RANGES[key]
    return max(low, min(high, value))


def decay_toward(value: float, target: float, dt_seconds: float, tau_seconds: float) -> float:
    """
    指数衰减：让 value 在 dt 秒内朝 target 靠近，时间常数为 tau。

    dt = 0        -> 返回原值
    dt = tau      -> 走完约 63% 的路程
    dt = 5 * tau  -> 基本贴合 target（剩余 <1%）

    对"往上涨"和"往下掉"是同一套公式：value < target 时会自动向上靠。
    """
    if dt_seconds <= 0 or tau_seconds <= 0:
        return value
    return target + (value - target) * math.exp(-dt_seconds / tau_seconds)


def apply_decay(state: dict[str, Any], now: float) -> dict[str, Any]:
    """输入一份状态快照，返回按 now 衰减后的新快照（不改原字典）。"""
    dt = max(0.0, now - float(state["last_update_time"]))
    new_state: dict[str, Any] = dict(state)
    for key, tau in TAU.items():
        new_state[key] = clamp(key, decay_toward(float(state[key]), BASELINE[key], dt, tau))
    new_state["last_update_time"] = now
    new_state["_dt"] = dt          # 便于日志/调试，写库前会剔除
    return new_state


# --------------------------------------------------------------------------- #
# 数据库层
# --------------------------------------------------------------------------- #

SCHEMA = """
CREATE TABLE IF NOT EXISTS pet_state (
    id               INTEGER PRIMARY KEY CHECK (id = 1),  -- 单例行，永远只有一条
    valence          REAL NOT NULL,
    arousal          REAL NOT NULL,
    dominance        REAL NOT NULL,
    hunger           REAL NOT NULL,
    affection        REAL NOT NULL,
    last_update_time REAL NOT NULL                        -- Unix 时间戳（秒，带小数）
);
"""


def _connect(db_path: str | None = None) -> sqlite3.Connection:
    """每次操作开一个短连接：简单、线程安全，够桌宠这种低 QPS 场景用。"""
    conn = sqlite3.connect(db_path or DB_PATH, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")      # 允许边读边写
    conn.execute("PRAGMA synchronous=NORMAL")    # 桌宠数据，不追求断电零丢失
    return conn


def init_db(db_path: str | None = None) -> None:
    """建表（幂等）。不写初始行，初始行由 get_state 按需创建。"""
    with closing(_connect(db_path)) as conn, conn:
        conn.executescript(SCHEMA)


def _row_to_state(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "valence": float(row["valence"]),
        "arousal": float(row["arousal"]),
        "dominance": float(row["dominance"]),
        "hunger": float(row["hunger"]),
        "affection": float(row["affection"]),
        "last_update_time": float(row["last_update_time"]),
    }


def _save(conn: sqlite3.Connection, state: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO pet_state (id, valence, arousal, dominance, hunger, affection, last_update_time)
        VALUES (1, :valence, :arousal, :dominance, :hunger, :affection, :last_update_time)
        ON CONFLICT(id) DO UPDATE SET
            valence = excluded.valence,
            arousal = excluded.arousal,
            dominance = excluded.dominance,
            hunger = excluded.hunger,
            affection = excluded.affection,
            last_update_time = excluded.last_update_time
        """,
        state,
    )


def _ensure_row(conn: sqlite3.Connection, now: float) -> dict[str, Any]:
    """读不到就按 DEFAULTS 创建一行。"""
    row = conn.execute("SELECT * FROM pet_state WHERE id = 1").fetchone()
    if row is None:
        state = {**DEFAULTS, "last_update_time": now}
        _save(conn, state)
        return state
    return _row_to_state(row)


# --------------------------------------------------------------------------- #
# 对外 API
# --------------------------------------------------------------------------- #

def get_state(db_path: str | None = None, now: float | None = None) -> dict[str, Any]:
    """
    读取状态：先按"距离上次更新时间过了多少秒"做衰减，落库，再返回。

    返回的 dict 额外带两个下划线字段（不是表字段）：
      _dt       本次沉降了多久（秒）
      _label    好感度等级文字
    这样第二步拼 Prompt 时可以直接用。
    """
    now = time.time() if now is None else now
    init_db(db_path)
    with closing(_connect(db_path)) as conn, conn:
        state = _ensure_row(conn, now)
        state = apply_decay(state, now)
        _save(conn, state)
    state["_label"] = affection_label(state["affection"])
    return state


def update_state(
    interaction: str,
    amount: float = 1.0,
    db_path: str | None = None,
    now: float | None = None,
    extra_delta: dict[str, float] | None = None,
) -> dict[str, Any]:
    """
    施加一次互动。

    interaction: INTERACTIONS 的键（chat / praise / scold / feed / play / ignore）
    amount:      倍率，1.0 = 标准强度
    extra_delta: 额外的手工增量，例如 {"valence": -5} 用于剧情特判

    流程：先衰减（补上离线期间的变化）→ 再叠加增量 → 截断 → 落库。
    顺序很重要：先衰减再加，避免离线三天的惩罚冲掉刚刚的互动。
    """
    if interaction not in INTERACTIONS:
        raise ValueError(f"未知互动类型 {interaction!r}，可选：{list(INTERACTIONS)}")
    now = time.time() if now is None else now

    state = get_state(db_path=db_path, now=now)          # 已衰减 + 已落库
    delta = {k: v * amount for k, v in INTERACTIONS[interaction].items()}
    for key, value in (extra_delta or {}).items():
        if key not in DEFAULTS:
            raise ValueError(f"未知属性 {key!r}")
        delta[key] = delta.get(key, 0.0) + value

    for key, value in delta.items():
        state[key] = clamp(key, float(state[key]) + value)
    state["last_update_time"] = now
    state["_label"] = affection_label(state["affection"])

    with closing(_connect(db_path)) as conn, conn:
        _save(conn, state)
    return state


def set_state(db_path: str | None = None, *, now: float | None = None,
              **overrides: float) -> dict[str, Any]:
    """直接改数值（调试/重置用），不做衰减。"""
    now = time.time() if now is None else now
    init_db(db_path)
    with closing(_connect(db_path)) as conn, conn:
        state = _ensure_row(conn, now)
        for key, value in overrides.items():
            if key not in DEFAULTS:
                raise ValueError(f"未知属性 {key!r}")
            state[key] = clamp(key, float(value))
        state["last_update_time"] = now
        _save(conn, state)
    state["_label"] = affection_label(state["affection"])
    return state


def reset(db_path: str | None = None, **overrides: float) -> dict[str, Any]:
    """恢复出厂设置（只在测试/换角色时用）。"""
    now = time.time()
    init_db(db_path)
    for key in overrides:
        if key not in DEFAULTS:
            raise ValueError(f"未知属性 {key!r}")
    state = {**DEFAULTS, "last_update_time": now}
    for key, value in overrides.items():
        state[key] = clamp(key, float(value))
    with closing(_connect(db_path)) as conn, conn:
        _save(conn, state)
    state["_label"] = affection_label(state["affection"])
    return state


def snapshot_prompt_line(state: dict[str, Any]) -> str:
    """
    一行/一长句中文摘要，直接塞进 System Prompt。

    由 descriptors.state_sentence 生成，包含定性描述 + 原始数值，
    这样模型既能理解"现在是什么感觉"，也能理解"强度有多大"。
    """
    return state_sentence(state)


# --------------------------------------------------------------------------- #
# 自测
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    TEST_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pet_state_test.db")
    if os.path.exists(TEST_DB):          # 每次测试都从干净数据库开始
        os.remove(TEST_DB)
    ENGINE = {"db_path": TEST_DB}

    def show(title: str, s: dict[str, Any]) -> None:
        print(
            f"{title:<28} "
            f"V={s['valence']:6.2f} A={s['arousal']:6.2f} D={s['dominance']:6.2f} "
            f"饥饿={s['hunger']:6.2f} 好感={s['affection']:6.2f} [{s['_label']}]"
        )

    print("=" * 78)
    print("1) 初始化：默认值应为 V=0 A=0 D=0 饥饿=50 好感=50")
    print("=" * 78)
    s = get_state(**ENGINE)
    show("初始状态", s)
    assert s["hunger"] == 50 and s["affection"] == 50

    print()
    print("=" * 78)
    print("2) 时间衰减：把 last_update_time 往前拨 4 小时（模拟离线）")
    print("=" * 78)
    now = time.time()
    set_state(TEST_DB, valence=70, arousal=60, dominance=80, hunger=20, affection=80)
    # 直接把 last_update_time 拨回去，这样就不用真的 sleep
    with closing(_connect(TEST_DB)) as conn, conn:
        conn.execute("UPDATE pet_state SET last_update_time = ? WHERE id = 1", (now - 4 * 3600,))
    s = get_state(**ENGINE)
    show("离线 4 小时后", s)
    print(f"  → 实际补算时差 {s['_dt'] / 3600:.2f} 小时")
    print("  → 饥饿度应上升，valence/arousal 应向 0 回落，好感度应向 50 回落")
    assert s["hunger"] > 20, "饥饿度应该随时间上涨"
    assert s["valence"] < 70, "情绪应该平复"
    assert 50 < s["affection"] < 80, "好感度应向 50 回落"

    print()
    print("=" * 78)
    print("3) 互动：聊天 +2% 好感、喂食 -25 饥饿（均含本次衰减）")
    print("=" * 78)
    s = update_state("chat", amount=2, **ENGINE)
    show("聊天 x2", s)
    s = update_state("feed", **ENGINE)
    show("喂食", s)
    assert s["hunger"] < 100

    print()
    print("=" * 78)
    print("4) 指数衰减曲线预览（从 100 出发，不落库）")
    print("=" * 78)
    print(f"{'时长':<14}{'valence(tau=30m)':>20}{'hunger(tau=4h)':>20}")
    for minutes in (0, 15, 30, 60, 240, 720):
        v = decay_toward(100, 0, minutes * 60, TAU["valence"])
        h = decay_toward(0, 100, minutes * 60, TAU["hunger"])
        print(f"{str(minutes) + ' 分钟':<14}{v:>20.2f}{h:>20.2f}")

    print()
    print("=" * 78)
    print("5) 边界：连续喂食 20 次，饥饿度不应低于 0")
    print("=" * 78)
    for _ in range(20):
        s = update_state("feed", **ENGINE)
    show("狂喂 20 次后", s)
    assert s["hunger"] == 0.0, f"应被截断到 0，实际 {s['hunger']}"

    print()
    print("=" * 78)
    print("6) 负效价：连骂 30 次应跌到 -100 并截断（傲娇需要负面空间）")
    print("=" * 78)
    for _ in range(30):
        s = update_state("scold", **ENGINE)
    show("连骂 30 次后", s)
    assert s["valence"] == -100.0, f"应截断到 -100，实际 {s['valence']}"
    assert s["affection"] >= 0.0

    print()
    print("=" * 78)
    print("7) Prompt 摘要行（第二步要用）")
    print("=" * 78)
    print("  " + snapshot_prompt_line(get_state(**ENGINE)))

    os.remove(TEST_DB)
    print()
    print("✅ 全部断言通过，测试库已清理。")
