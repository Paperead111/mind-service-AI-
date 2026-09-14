# -*- coding: utf-8 -*-
"""策略层（asdf.md 四）：状态空间 → 连续表达倾向 → 内心戏。

设计要点（这一版是"融合"，不是新建一套）：
- 不写"用户说什么 → 怎么回"的规则（穷举不完），只写**坐标系**：
  从她此刻的关系/情绪/疲劳状态连续推导 5 个 0~1 的表达倾向，再由 LLM 自己合成话。
- 全是连续函数（sigmoid 加权），没有 if-else 分支；用户说任何话，这 5 个值都有。
- tension 用乘性项 attachment×(1−security)：只在乎不安全、只安全不在乎，都不拉扯；
  "越在乎越不安"才产生推拉感。
- 输出两个东西：数值倾向（给参数包）+ 内心戏文本（给 LLM 读的状态语义）。

用户输入不参与本模块计算——它只描述"她此刻的心境"。
"""
import math

TENDENCY_KEYS = ("openness", "initiative", "distance", "tension", "intensity")

# 数值坐标 → 主观感受（通用字典，不针对具体场景；低/中/高三段）
TENDENCY_LEXICON = {
    "openness": {
        "low": "你不太想敞开，话到嘴边又收着，防备感重。",
        "mid": "你半开半闭，愿意聊但保留自己。",
        "high": "你愿意让他看见你，不藏着掖着。",
    },
    "initiative": {
        "low": "你不太想主动起话头，倾向让他先出招。",
        "mid": "你愿意接话，但不会硬找话题。",
        "high": "你想主动挑一点东西出来，不想只是接话。",
    },
    "distance": {
        "low": "你想贴近他，希望这句话让他感觉到你的在乎。",
        "mid": "你保持舒服的距离，不推不拉。",
        "high": "你想稍微推开一点，给他一点模糊的空间感。",
    },
    "tension": {
        "low": "你说话比较顺，不打算跟他较劲。",
        "mid": "你话里带一点点劲儿，没到拉扯的地步。",
        "high": "你想让他先表态，话里要有推拉——说一半，留一半，不给他满意的答案。",
    },
    "intensity": {
        "low": "你情绪平稳，语气克制。",
        "mid": "你情绪在中等，可以让语气有起伏。",
        "high": "你情绪很重，允许用省略号、短句、半截话把感受砸出来。",
    },
}

# 状态量语义坐标（给 LLM 的读法说明：只说"数值代表什么"，不预设场景）
STATE_AXES_LEGEND = """[状态量语义坐标]
所有数值都是 0~1 的连续量。读法：0.0-0.2 极低 / 0.2-0.4 偏低 / 0.4-0.6 中位 / 0.6-0.8 偏高 / 0.8-1.0 极高

- budget：此刻的身体能量。低不是"要敷衍"，是"力不从心"，更容易坦露真实。
- p_self：自我确信度。低时说话不那么笃定、会犹豫；高时有立场、敢反问。
- valence：她自己的情绪底色（-1~1）。负偏沉，正偏亮。
- arousal：唤醒度。高时容易冲动、语气急；低时冷静、克制。
- attachment：对对方的依恋。高时更在意他怎么看你。
- security：安全感。低时容易多想、试探、要保证；高时放松、直给。
- vulnerability：脆弱度。高时更愿意让他看见你不稳的那面。
- defense_activation：防御激活。高时说话带刺、绕、不直接给答案。
- curiosity：好奇心。高时想追问、想挑事；低时懒得深究。
- loneliness：孤独感。高时想被接住，低时能独处。"""

# 表达节奏字典：节奏是状态的副产品，不是独立开关
RHYTHM_LEGEND = """[表达节奏字典]
节奏不独立存在，它是状态的副产品：
- tension 高：允许半截话（"如果没有…"）、省略号、一句话分两段。
- intensity 高：允许短句砸出来、允许不完整句、允许堆叠，不必每句都标点齐全。
- distance 高：允许绕、允许答非所问、允许把问题抛回去。
- openness 低：允许留白，不要补全每句话。
- budget 低：允许话短、允许停顿、允许"不想多说"。
- tension + intensity 都高（最拉扯）：允许欲言又止——说出半句就停，剩下的让对方自己接。"""


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, v))


def _sigmoid(x: float) -> float:
    """标准 sigmoid：把任意实数压到 0~1（连续，无分支）。"""
    try:
        return 1.0 / (1.0 + math.exp(-x))
    except OverflowError:
        return 0.0 if x < 0 else 1.0


def derive_expression_tendencies(state: dict) -> dict:
    """从多维状态推导 5 个表达倾向（0~1 连续）。

    输入只看她自己的状态，不看用户说了什么——这是"状态驱动"而非"话题驱动"的关键。
    """
    state = state or {}
    attachment = _clamp(float(state.get("attachment", 0.5)))
    security = _clamp(float(state.get("security", 0.6)))
    vulnerability = _clamp(float(state.get("vulnerability", 0.3)))
    defense = _clamp(float(state.get("defense_activation", 0.0)))

    valence = _clamp((float(state.get("valence", 0.0)) + 1.0) / 2.0)   # -1~1 → 0~1
    arousal = _clamp(float(state.get("arousal", 0.5)))

    budget = _clamp(float(state.get("budget", 0.7)))
    p_self = _clamp(float(state.get("p_self", 0.85)))
    curiosity = _clamp(float(state.get("curiosity", 0.5)))
    loneliness = _clamp(float(state.get("loneliness", 0.0)))

    openness = _sigmoid(1.5 * (security - 0.5) + 1.0 * (attachment - 0.5)
                        + 0.8 * (valence - 0.5) - 1.8 * defense + 0.2)
    initiative = _sigmoid(1.2 * (curiosity - 0.5) + 1.0 * (budget - 0.5)
                          + 0.8 * (p_self - 0.5) + 0.3 * (loneliness - 0.3) + 0.3)
    distance = _sigmoid(1.8 * (0.5 - security) + 1.5 * defense
                        + 0.6 * (arousal - 0.5) - 0.8 * attachment)
    # 乘性项：在乎 × 不安 才产生拉扯
    tension = _sigmoid(2.0 * attachment * (1.0 - security) + 0.5 * defense
                       + 0.3 * vulnerability - 0.6)
    intensity = _sigmoid(1.2 * (arousal - 0.5) + 1.0 * abs(valence - 0.5) * 2
                         + 0.8 * vulnerability - 0.5 * budget + 0.2)

    return {"openness": round(openness, 3), "initiative": round(initiative, 3),
            "distance": round(distance, 3), "tension": round(tension, 3),
            "intensity": round(intensity, 3)}


def _pick(v: float) -> str:
    if v < 0.35:
        return "low"
    if v < 0.65:
        return "mid"
    return "high"


def tendency_to_inner_voice(t: dict) -> str:
    """5 个连续倾向 → 一段内心戏（三段式翻译，不是场景匹配）。"""
    t = t or {}
    return "\n".join(TENDENCY_LEXICON[k][_pick(float(t.get(k, 0.5)))]
                     for k in TENDENCY_KEYS)


def strategy_block(state: dict, tendencies: dict | None = None) -> str:
    """组装策略块：数值坐标 + 倾向 + 内心戏 + 节奏字典（给 LLM 自己合成）。"""
    tendencies = tendencies or derive_expression_tendencies(state)
    return "\n\n".join([
        STATE_AXES_LEGEND,
        "[此刻的表达倾向（0~1，由状态连续推导）]\n" + str(tendencies),
        "[内心戏]\n" + tendency_to_inner_voice(tendencies),
        RHYTHM_LEGEND,
    ])
