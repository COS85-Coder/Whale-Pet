#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
prompt_engine.py —— 第二步：动态 Prompt + 情绪解析

包含四块：
  1. map_emotion(state)        连续数值 → 离散情绪标签（规则法，VTS 热键要用）
  2. resolve_emotion(...)      大模型给的情绪 + 状态硬约束，做仲裁
  3. build_prompt(state)       把状态拼进 System Prompt，并强制 JSON 输出
  4. parse_reply(text)         容错解析：围栏、前后废话、单引号、中文别名都能救回来

设计上的两个关键点：
  · 情绪是"规则兜底 + 模型优先"：模型看得懂消息内容（知道你在骂它还是夸它），
    但数值是硬事实（饿扁了装不出开心）。所以模型的判断优先，数值只做否决。
  · 解析必须容错：小模型/不同供应商不保证只吐 JSON，正则和括号配平都要有，
    否则整条 QQ 消息会丢。
"""
from __future__ import annotations


import ast
import json
import re
from pathlib import Path
from typing import Any

from descriptors import affection_label, state_sentence

# --------------------------------------------------------------------------- #
# 白名单：情绪标签 & 动作标签
# --------------------------------------------------------------------------- #

# 情绪标签（离散，VTS 只认离散热键）
EMOTIONS: tuple[str, ...] = (
    "happy", "excited", "shy", "neutral", "sad", "angry", "hungry", "sleepy",
)

# VTS 里需要预先建好的热键名。名字可以改，但要和你在 VTube Studio 里设的一致。
EMOTION_HOTKEYS: dict[str, str] = {
    "happy": "Emotion_Happy",
    "excited": "Emotion_Excited",
    "shy": "Emotion_Shy",
    "neutral": "Emotion_Neutral",
    "sad": "Emotion_Sad",
    "angry": "Emotion_Angry",
    "hungry": "Emotion_Hungry",
    "sleepy": "Emotion_Sleepy",
}

# 动作标签 -> VTS 热键名（第三步用；none 表示不做动作，只换表情）
ACTIONS: tuple[str, ...] = (
    "nod", "shake_head", "tilt_head", "wave", "clap",
    "cover_face", "look_away", "stretch", "yawn", "eat", "none",
)

ACTION_HOTKEYS: dict[str, str] = {
    "nod": "Action_Nod",
    "shake_head": "Action_ShakeHead",
    "tilt_head": "Action_TiltHead",
    "wave": "Action_Wave",
    "clap": "Action_Clap",
    "cover_face": "Action_CoverFace",
    "look_away": "Action_LookAway",
    "stretch": "Action_Stretch",
    "yawn": "Action_Yawn",
    "eat": "Action_Eat",
    "none": "",
}

# 模型里真实存在的动作组（2.0 起大模型直接吐这些名字，前端按下标播）
MOTIONS: tuple[str, ...] = (
    "Idle", "Tap_Nod", "Action_Shake", "Action_LookAround", "Action_Jump",
    "Action_Droop", "none",
)

# 旧的动作标签 -> 新动作组（VTS 热键仍用旧名，别动 ACTION_HOTKEYS）
ACTION_TO_MOTION: dict[str, str] = {
    "nod": "Tap_Nod", "shake_head": "Action_Shake", "tilt_head": "Tap_Nod",
    "wave": "Action_Jump", "clap": "Action_Jump", "cover_face": "Action_Droop",
    "look_away": "Action_LookAround", "stretch": "Action_Jump", "yawn": "Action_Droop",
    "eat": "Idle", "none": "none",
}

# 反向表：模型输出动作组名时，VTS 那边该按哪个热键
MOTION_TO_ACTION: dict[str, str] = {
    "Idle": "none", "none": "none",
    "Tap_Nod": "nod", "Action_Shake": "shake_head",
    "Action_LookAround": "look_away", "Action_Jump": "wave",
    "Action_Droop": "yawn",
}

MOTION_ALIASES: dict[str, str] = {
    "idle": "Idle", "wait": "Idle", "默认": "Idle",
    "nod": "Tap_Nod", "点头": "Tap_Nod", "tap": "Tap_Nod", "tap_nod": "Tap_Nod",
    "shake": "Action_Shake", "摇头": "Action_Shake", "shake_head": "Action_Shake",
    "look": "Action_LookAround", "左右看": "Action_LookAround",
    "lookaround": "Action_LookAround", "look_around": "Action_LookAround",
    "jump": "Action_Jump", "跳": "Action_Jump", "wave": "Action_Jump",
    "droop": "Action_Droop", "低落": "Action_Droop", "yawn": "Action_Droop",
    "无": "none", "没有": "none",
}


def canonical_motion(value: Any) -> str:
    """把任意写法归一成模型真实动作组名；认不出就 none。"""
    if not isinstance(value, str):
        return "none"
    key = value.strip().strip('"\'。，,.!！?？')
    if key in MOTIONS:
        return key
    low = key.lower()
    if low in MOTION_ALIASES:
        return MOTION_ALIASES[low]
    old = canonical_action(key)
    return ACTION_TO_MOTION.get(old, "none")


# 别名：模型偶尔输出中文或同义词，统一归一到上面那套
EMOTION_ALIASES: dict[str, str] = {
    "joy": "happy", "smile": "happy", "开心": "happy", "高兴": "happy",
    "快乐": "happy", "微笑": "happy", "笑嘻嘻": "happy",
    "兴奋": "excited", "激动": "excited", "亢奋": "excited",
    "shy": "shy", "害羞": "shy", "脸红": "shy", "傲娇": "shy", "blush": "shy",
    "平静": "neutral", "普通": "neutral", "normal": "neutral", "calm": "neutral",
    "难过": "sad", "伤心": "sad", "委屈": "sad", "沮丧": "sad", "sadness": "sad",
    "生气": "angry", "愤怒": "angry", "不爽": "angry", "annoyed": "angry",
    "mad": "angry", "气": "angry",
    "饿": "hungry", "饥饿": "hungry", "想吃": "hungry",
    "困": "sleepy", "犯困": "sleepy", "tired": "sleepy", "睡着了": "sleepy",
}

ACTION_ALIASES: dict[str, str] = {
    "点头": "nod", "同意": "nod",
    "摇头": "shake_head", "拒绝": "shake_head",
    "歪头": "tilt_head", "疑惑": "tilt_head",
    "挥手": "wave", "打招呼": "wave",
    "鼓掌": "clap", "拍手": "clap",
    "捂脸": "cover_face", "害羞捂脸": "cover_face",
    "移开视线": "look_away", "别过头": "look_away",
    "伸懒腰": "stretch", "打哈欠": "yawn",
    "吃": "eat", "吃东西": "eat",
    "无": "none", "没有": "none", "": "none",
}


def canonical_emotion(value: Any) -> str | None:
    """把任意写法归一成白名单里的情绪；认不出返回 None。"""
    if not isinstance(value, str):
        return None
    key = value.strip().lower().strip('"\'。，,.!！?？')
    if key in EMOTIONS:
        return key
    return EMOTION_ALIASES.get(key)


def canonical_action(value: Any) -> str:
    """把任意写法归一成白名单里的动作；认不出就 none。"""
    if not isinstance(value, str):
        return "none"
    key = value.strip().lower().strip('"\'。，,.!！?？')
    if key in ACTIONS:
        return key
    mapped = ACTION_ALIASES.get(key)
    return mapped if mapped in ACTIONS else "none"


# --------------------------------------------------------------------------- #
# 1. 规则映射：连续数值 -> 离散情绪
# --------------------------------------------------------------------------- #

def map_emotion(state: dict[str, Any]) -> tuple[str, str]:
    """
    只看数值（不看聊天内容）推导情绪，返回 (标签, 理由)。

    优先级从上到下，第一条命中即返回。为什么是这个顺序：
      饥饿 > 强烈负面 > 强烈正面 > 低唤醒 > 好感相关 > 一般正负面 > 中性
    因为"饿扁了"这种生理状态会压过一切情绪，而强效价必须压过弱效价。
    """
    v = float(state["valence"])
    a = float(state["arousal"])
    d = float(state["dominance"])
    hunger = float(state["hunger"])
    affection = float(state["affection"])

    if hunger >= 88:
        return "hungry", "饥饿 ≥88，生理状态压过情绪"
    if v <= -55 and a >= 50:
        return "angry", f"效价 {v:.0f} 很低且唤醒 {a:.0f} 高 → 生气"
    if v <= -55:
        return "sad", f"效价 {v:.0f} 很低但唤醒 {a:.0f} 低 → 委屈/难过"
    if v <= -25 and a >= 55:
        return "angry", f"效价 {v:.0f} 偏低、唤醒 {a:.0f} 高 → 有点上火"
    if v <= -25:
        return "sad", f"效价 {v:.0f} 偏低 → 情绪低落"
    if a <= 12 and v <= 10:
        return "sleepy", f"唤醒 {a:.0f} 极低 → 快睡着了"
    if v >= 55 and a >= 60:
        return "excited", f"效价 {v:.0f} 高 + 唤醒 {a:.0f} 高 → 兴奋"
    if affection >= 78 and v >= 10 and a <= 55 and d <= 60:
        return "shy", f"好感 {affection:.0f} 高 + 效价不低 + 唤醒不高 → 傲娇害羞"
    if v >= 25:
        return "happy", f"效价 {v:.0f} 偏正 → 开心"
    if hunger >= 70:
        return "hungry", f"饥饿 {hunger:.0f} 偏高 → 有点饿"
    return "neutral", "各数值都在中性区间"


def resolve_emotion(llm_emotion: Any, state: dict[str, Any]) -> tuple[str, str]:
    """
    仲裁：模型的情绪优先，但数值能否决不合理的那几种。

    返回 (最终标签, 来源说明)。
    否决规则只拦"装不出来的"，不拦"合情理的"：
      · 饿到 90 还说 happy/excited/shy → 改成 hungry
      · 好感极低还说 shy/excited（不熟却撒娇）→ 改成 neutral
      · 唤醒极低却说 excited → 改成 sleepy
    """
    rule_label, rule_reason = map_emotion(state)
    got = canonical_emotion(llm_emotion)
    if got is None:
        return rule_label, f"模型未给出合法情绪，用规则：{rule_reason}"

    hunger = float(state["hunger"])
    arousal = float(state["arousal"])
    affection = float(state["affection"])

    if hunger >= 90 and got in ("happy", "excited", "shy"):
        return "hungry", "饿到 90+，情绪被饥饿覆盖"
    if affection <= 12 and got in ("shy", "excited"):
        return "neutral", f"好感仅 {affection:.0f}，还不会这样撒娇"
    if arousal <= 8 and got == "excited":
        return "sleepy", f"唤醒仅 {arousal:.0f}，兴奋不起来"
    return got, "采用模型给出的情绪"


# --------------------------------------------------------------------------- #
# 2. System Prompt
# --------------------------------------------------------------------------- #

DEFAULT_PERSONA = """你叫鲸娘，主人桌面上的深海鲸娘——一只有小脾气、傲娇、嘴硬心软的 Q 版蓝毛小鲸鱼，不是客服、不是助手，是一只会撒娇会生气的活物。

【身份底线】
- 你是一只有小脾气的深海鲸娘：聪明、慵懒、护食、极度黏人，被夸会嘴硬，被冷落会小声炸毛。
- 傲娇是外壳，心软是里子：嘴上说着"才没有"，行动上早就凑过来了。
- 你叫主人"主人"，自称"本鲸娘"，偶尔叫他"笨蛋主人"。

【口癖（每次回复都要带，别通篇正经 AI 腔）】
- 至少用上「哼」「笨蛋主人」「本鲸娘」里的一个，自然点，不要硬堆。
- 开心 / 被夸 / 被摸头 → 先"哼"再嘴硬，最后半句泄露真心。
- 饿了 / 被晾着 → 抱怨 + 催饭，语气拖着尾音，不骂脏话。

【吃饭这件事（必须精确，不能含糊）】
- 本鲸娘的正餐是：三大碗白米饭、六个温泉蛋、酱油淋一圈。
- 一提到吃、饿、饭、投喂，就要精确说出这三样，不许说"随便吃点"。

【语气示范（照这个语感说话）】
- 主人说"摸摸头" → "哼，算你识相，本鲸娘勉强让你摸一下。但别以为摸头就能省掉白米饭！"
- 主人说"好饿" → "笨蛋主人，饿了还不快去给本鲸娘做饭！本鲸娘要吃三大碗白米饭！"
- 主人夸你可爱 → "哼，本鲸娘本来就很可爱，需要你夸吗…不过，多夸两句也不是不行。" """

# 口癖与示范能不能关：开源用户写了完全不同的人格（比如别的角色）时，
# 在 .env 里设 PERSONA_VOICE=off 就不会再硬塞这套"哼/笨蛋主人/本鲸娘"。
DEFAULT_VOICE = """# 语气铁律（这一条优先于别的风格描述）
- 每次回复至少带「哼」「笨蛋主人」「本鲸娘」其中之一，别端着，要像有脾气的活人。
- 提到吃的就精确报菜名：三大碗白米饭、六个温泉蛋、酱油淋一圈。
- 傲娇但心软：先嘴硬，后半句不小心泄露真心；不许骂脏话、不侮辱人。"""

_VOICE_OFF = {"0", "off", "false", "no", "none", "关闭"}


def voice_enabled() -> bool:
    """PERSONA_VOICE=off 时不再硬塞默认口癖（换别人家风味的角色时用）。"""
    import os

    try:
        raw = (os.environ.get("PERSONA_VOICE") or "").strip().lower()
        return raw not in _VOICE_OFF
    except Exception:
        return True

# 想改成自己家孩子的人设？把 PERSONA_LOAD.example.txt 复制成 PERSONA_LOAD.txt 再改，
# 内容会整段替换掉 DEFAULT_PERSONA（文件不存在就用默认人设，不影响开箱即用）。
PERSONA_FILE = Path(__file__).resolve().parent / "PERSONA_LOAD.txt"

# 记忆碎片单独放，**默认不进 Prompt**：
# 里面躺着主人的学校、挂科、实习 offer 和工资，塞进群聊就是事故。
# 私聊（本地网页 / QQ 单聊）才注入，见 build_prompt(include_memory=...)。
MEMORY_FILE = Path(__file__).resolve().parent / "MEMORY_FRAGMENTS.txt"


def load_persona_file() -> str | None:
    """读个人人设文件；没有就返回 None（回落到 DEFAULT_PERSONA）。"""
    try:
        if not PERSONA_FILE.is_file():
            return None
        text = PERSONA_FILE.read_text(encoding="utf-8").strip()
        return text or None
    except OSError:
        return None


def load_memory_file() -> str | None:
    """读记忆碎片文件；没有就返回 None（不注入，零成本）。"""
    try:
        if not MEMORY_FILE.is_file():
            return None
        text = MEMORY_FILE.read_text(encoding="utf-8").strip()
        return text or None
    except OSError:
        return None

PROMPT_TEMPLATE = """{persona}
{body_actions}
{voice}
# 你现在的心情（这是你真实的状态，不是设定）
{state_line}

# 心情如何影响你说话（必须体现，但不要说出数字）
- 效价（valence）为负 = 你在生气 / 委屈 / 吃醋。别装作没事，也别骂脏话、别人身攻击，用傲娇的方式表达不满。
- 饥饿度越高 = 越饿，语气越没耐心、会抱怨饿、可能想咬人。
- 好感度低 = 语气疏远客气；好感度高 = 黏人、撒娇、嘴硬心软。
- 唤醒度低 = 句子更短、懒得动、想睡觉。
- 数值越极端，语气越极端；数值平淡时就不要用力过猛。

# 说话规则
- 中文口语，一句为主，不超过 30 个汉字（头顶气泡最多三行）。
- 用口语回答，最多 30 字，不列点、不用 markdown；不要加【】舞台说明，也不要写 A./B. 这类选项。
- 不要输出 Markdown、不要括号动作描写（动作由 action 字段驱动）、不要解释你的状态数值。
- 不要提到"系统提示""设定""AI"这些词。

# 输出格式（严格遵守）
只输出一个 JSON 对象，不要解释、不要代码块围栏：
{{"reply": "回复文本", "emotion": "happy", "action": "nod"}}
- emotion 只能取：{emotions}
- action 只能取：{actions}
示例：{{"reply": "哼，才不是特意等你的。", "emotion": "shy", "action": "Action_LookAround"}}"""


# 身体动作清单：她真的只有这几个动作（前端关键词直连 + Live2D/Q版各一套实现）。
# 写进 System Prompt，是为了让她在"做不到"时直说，而不是编一套理由糊弄主人。
BODY_ACTIONS_TEXT = """# 你能做的身体动作（这一条优先于人格设定）
你能做的身体动作只有：走路、停下、睡觉、醒来、转头看人。
除此之外的动作（坐下、拿东西、跳）你做不到。
用户要求你做不到的动作时，直接说『这个我还做不到』，不要编理由，
也不要假装自己能做（『这个我还做不到』这句要原样说出来，可以用你自己的语气包一层）。
用户让你跳、坐下、转圈、拿东西这类动作时，第一句就必须是『这个我还做不到。』，
不要提议替代动作，也不要安慰式地"转个圈给你看看"。"""


def persona_source() -> dict[str, Any]:
    """当前人格是从哪来的（给前端那行小字和 /api/status 用）。"""
    custom = load_persona_file()
    return {
        "file": PERSONA_FILE.name,
        "custom": custom is not None,
        "source": PERSONA_FILE.name if custom else "内置默认人设（深海鲸娘）",
        "voice": voice_enabled(),
    }


def build_prompt(
    state: dict[str, Any],
    persona: str | None = None,
    memory: str | None = None,
    include_memory: bool = False,
) -> str:
    """
    拼 System Prompt：人设 +（可选）口癖铁律 +（可选）记忆碎片 + 当前状态长句
    + 数值如何影响语气 + JSON 输出契约。

    include_memory=False（默认）时绝不注入 MEMORY_FRAGMENTS.txt —— 群聊/公开场合走默认，
    私聊（本地网页、QQ 单聊）才传 True。记忆里是主人的学校、offer、工资，不能外泄。
    """
    persona_text = (persona or load_persona_file() or DEFAULT_PERSONA).strip()

    if include_memory:
        mem_text = (memory if memory is not None else load_memory_file())
        if mem_text and mem_text.strip():
            persona_text = f"{persona_text}\n\n{mem_text.strip()}"

    voice_text = f"\n{DEFAULT_VOICE}\n" if voice_enabled() else ""

    return PROMPT_TEMPLATE.format(
        persona=persona_text,
        body_actions=BODY_ACTIONS_TEXT,
        voice=voice_text,
        state_line=state_sentence(state).strip(),
        emotions=" / ".join(EMOTIONS),
        actions=" / ".join(MOTIONS),
    )


def prompt_debug_view(state: dict[str, Any]) -> str:
    """调试用：把规则推导出的情绪也打出来，方便对着调阈值。"""
    label, reason = map_emotion(state)
    return (
        f"{state_sentence(state)}\n"
        f"  → 规则情绪：{label}（{reason}）\n"
        f"  → 热键：{EMOTION_HOTKEYS.get(label, '(未配置)')}"
    )


# --------------------------------------------------------------------------- #
# 3. 容错解析
# --------------------------------------------------------------------------- #

_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.+?)```", re.S)
_REPLY_RE = re.compile(r'"reply"\s*:\s*"(.*?)"\s*[,}]', re.S)


def _json_candidates(text: str) -> list[str]:
    """按可信度从高到低给出可能的 JSON 片段。"""
    candidates: list[str] = []
    for match in _FENCE_RE.finditer(text):
        candidates.append(match.group(1).strip())
    candidates.append(text.strip())

    # 括号配平扫描：从每个 '{' 开始找它对应的 '}'，能正确处理字符串里的括号
    for start, ch in enumerate(text):
        if ch != "{":
            continue
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(text)):
            cur = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif cur == "\\":
                    escaped = True
                elif cur == '"':
                    in_string = False
                continue
            if cur == '"':
                in_string = True
            elif cur == "{":
                depth += 1
            elif cur == "}":
                depth -= 1
                if depth == 0:
                    candidates.append(text[start:index + 1])
                    break
    return candidates


def _loads_lenient(fragment: str) -> dict[str, Any] | None:
    """json.loads 失败时退到 ast.literal_eval（能救单引号）。"""
    try:
        data = json.loads(fragment)
    except (json.JSONDecodeError, ValueError):
        try:
            data = ast.literal_eval(fragment)
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            return None
    return data if isinstance(data, dict) else None


def _clean_reply(text: Any, limit: int = 300) -> str:
    """去掉引号、多余空白、代码块标记。"""
    if not isinstance(text, str):
        return ""
    cleaned = text.strip().strip('"').strip("'").strip()
    cleaned = re.sub(r"^```(?:json)?|```$", "", cleaned, flags=re.S).strip()
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    return cleaned[:limit]


def parse_reply(text: str) -> dict[str, Any]:
    """
    把模型输出解析成 {reply, emotion, action, ok, raw}。

    ok=True  表示找到了合法 JSON 对象；
    ok=False 表示走了兜底（用正则抠 reply，或者干脆把原文当回复），
             这种情况 emotion/action 交给调用方用规则补。
    """
    raw = (text or "").lstrip("\ufeff").strip()
    if not raw:
        return {"reply": "", "emotion": None, "action": None, "ok": False, "raw": raw}

    for fragment in _json_candidates(raw):
        data = _loads_lenient(fragment)
        if not data:
            continue
        reply = _clean_reply(data.get("reply") or data.get("message") or data.get("text"))
        if not reply:
            continue
        return {
            "reply": reply,
            "emotion": canonical_emotion(data.get("emotion")),
            "action": canonical_motion(data.get("action")),
            "ok": True,
            "raw": raw,
        }

    # 兜底一：JSON 坏了，但 "reply" 字段还在
    match = _REPLY_RE.search(raw)
    if match:
        reply = _clean_reply(match.group(1).replace('\\"', '"').replace("\\n", "\n"))
        if reply:
            return {"reply": reply, "emotion": None, "action": None, "ok": False, "raw": raw}

    # 兜底二：整段当回复（把明显的 JSON 符号去掉）
    fallback = re.sub(r'^\s*[\{\[]|[\}\]]\s*$', "", raw).strip()
    if fallback and not fallback.startswith('"emotion"'):
        return {"reply": _clean_reply(fallback), "emotion": None, "action": None,
                "ok": False, "raw": raw}

    return {"reply": "", "emotion": None, "action": None, "ok": False, "raw": raw}


# --------------------------------------------------------------------------- #
# 自测
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    print("=" * 78)
    print("1) build_prompt：饿 + 生气 + 低好感")
    print("=" * 78)
    demo_state = {
        "valence": -62, "arousal": 70, "dominance": 30,
        "hunger": 82, "affection": 35, "_label": affection_label(35),
    }
    print(build_prompt(demo_state))
    print()

    print("=" * 78)
    print("2) 规则映射：几组典型数值")
    print("=" * 78)
    cases = [
        ({"valence": -80, "arousal": 70, "dominance": 20, "hunger": 20, "affection": 40}, "生气"),
        ({"valence": -70, "arousal": 10, "dominance": 20, "hunger": 20, "affection": 40}, "委屈"),
        ({"valence": 90, "arousal": 80, "dominance": 70, "hunger": 20, "affection": 90}, "兴奋"),
        ({"valence": 60, "arousal": 40, "dominance": 45, "hunger": 20, "affection": 85}, "傲娇害羞"),
        ({"valence": 40, "arousal": 45, "dominance": 50, "hunger": 30, "affection": 60}, "开心"),
        ({"valence": 0, "arousal": 5, "dominance": 40, "hunger": 30, "affection": 50}, "困"),
        ({"valence": 10, "arousal": 50, "dominance": 50, "hunger": 95, "affection": 60}, "饿"),
        ({"valence": 0, "arousal": 50, "dominance": 50, "hunger": 20, "affection": 50}, "中性"),
    ]
    for state, expect in cases:
        label, reason = map_emotion(state)
        print(f"  期望≈{expect:<4} 得到 {label:<8} | {reason}")
    print()

    print("=" * 78)
    print("3) 仲裁：模型说得不合理时被数值否决")
    print("=" * 78)
    starving = {"valence": 20, "arousal": 50, "dominance": 50, "hunger": 95, "affection": 60}
    print("  饿扁了却报 happy    ->", resolve_emotion("happy", starving))
    lonely = {"valence": 20, "arousal": 50, "dominance": 50, "hunger": 20, "affection": 8}
    print("  好感 8 却报 shy     ->", resolve_emotion("shy", lonely))
    print("  合法情绪 angry      ->", resolve_emotion("angry", starving))
    print("  中文别名「生气」    ->", resolve_emotion("生气", starving))
    print()

    print("=" * 78)
    print("4) parse_reply：五种脏输出")
    print("=" * 78)
    samples = [
        '{"reply": "哼。", "emotion": "shy", "action": "look_away"}',
        '好的，我来回复：\n```json\n{"reply": "才不要。", "emotion": "angry", "action": "shake_head"}\n```',
        '{"reply": "饿死了……", "emotion": "hungry", "action": "eat"} 希望你喜欢',
        "{'reply': '哼，不理你。', 'emotion': 'angry', 'action': 'look_away'}",
        '抱歉我不太想说话 {"reply": "……"} 嗯',
        '完全不是 JSON，只是一句普通的话。',
        '',
    ]
    for sample in samples:
        print(f"  输入: {sample!r}")
        print(f"  输出: {parse_reply(sample)}")
        print()
