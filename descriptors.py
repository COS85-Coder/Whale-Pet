#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
descriptors.py —— 数值 → 中文 的翻译层

为什么单独一个文件：
  state_manager 要用它生成 _label 和 Prompt 摘要行，
  prompt_engine 要用它把数值写进 System Prompt，
  两边都用，放这里就不会互相 import 成环。

这里全是纯函数：输入数字，输出字符串，不碰数据库、不碰网络。
"""

from __future__ import annotations

from typing import Any

# 好感度分级：(门槛, 名称)，从低到高
AFFECTION_TIERS: list[tuple[float, str]] = [
    (0, "冷淡"),
    (20, "陌生"),
    (40, "眼熟"),
    (60, "亲近"),
    (80, "信任"),
    (95, "依恋"),
]

# 饥饿度分段：(上限, 描述)，从"撑"到"饿扁"
HUNGER_TIERS: list[tuple[float, str]] = [
    (10, "刚吃饱，肚子撑撑的"),
    (35, "不饿"),
    (60, "有点饿了"),
    (85, "很饿"),
    (101, "快饿扁了，饿得没力气"),
]


def valence_label(v: float) -> str:
    """效价 -100~100 → 心情描述。负数是生气/委屈/吃醋。"""
    if v <= -85:
        return "气炸了/委屈到极点"
    if v <= -60:
        return "非常不高兴"
    if v <= -25:
        return "有点不高兴"
    if v >= 85:
        return "开心得冒泡"
    if v >= 60:
        return "非常开心"
    if v >= 25:
        return "有点开心"
    return "心情平平"


def arousal_label(a: float) -> str:
    """唤醒度 0~100 → 精神/亢奋程度。"""
    if a <= 12:
        return "昏昏欲睡"
    if a <= 35:
        return "有点犯困"
    if a <= 65:
        return "精神一般"
    if a <= 85:
        return "精神很好"
    return "兴奋得坐不住"


def dominance_label(d: float) -> str:
    """支配感 0~100 → 底气强弱。"""
    if d <= 20:
        return "底气很不足"
    if d <= 40:
        return "有点没底气"
    if d <= 65:
        return "平常心"
    if d <= 85:
        return "有点小得意"
    return "底气十足"


def hunger_label(h: float) -> str:
    """饥饿度 0~100 → 饿的程度。"""
    for upper, text in HUNGER_TIERS:
        if h < upper:
            return text
    return HUNGER_TIERS[-1][1]


def affection_label(affection: float) -> str:
    """好感度 → 文字等级。"""
    label = AFFECTION_TIERS[0][1]
    for threshold, name in AFFECTION_TIERS:
        if affection >= threshold:
            label = name
    return label


def state_sentence(state: dict[str, Any]) -> str:
    """
    把整份状态压成一句完整的中文长句（带数值，便于模型感知强度）。

    示例：
      鲸娘此刻心情有点不高兴（效价 -38/100，负数代表生气委屈），
      精神很好（唤醒 72/100），底气有点没底气（支配 35/100）；
      肚子已经很饿了（饥饿 78/100）；对主人是「亲近」的（好感 64/100，50 是中性线）。
    """
    return (
        f"鲸娘此刻心情「{valence_label(state['valence'])}」"
        f"（效价 {state['valence']:.0f}/100，负数是生气/委屈/吃醋，正数是开心），"
        f"{arousal_label(state['arousal'])}（唤醒 {state['arousal']:.0f}/100），"
        f"{dominance_label(state['dominance'])}（支配 {state['dominance']:.0f}/100）；"
        f"{hunger_label(state['hunger'])}（饥饿 {state['hunger']:.0f}/100）；"
        f"对主人是「{affection_label(state['affection'])}」的"
        f"（好感 {state['affection']:.0f}/100，50 是中性线）。"
    )


if __name__ == "__main__":
    demo = {"valence": -38, "arousal": 72, "dominance": 35, "hunger": 78, "affection": 64}
    print(state_sentence(demo))
    print()
    for v in (-100, -60, -24, 0, 30, 70, 100):
        print(f"  valence {v:>5} -> {valence_label(v)}")
