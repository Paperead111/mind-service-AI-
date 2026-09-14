"""生成参数包：主路径 LLM 的唯一数值输入（R10 起逐步充实，R11′-R24 各阶段补齐字段）。

v4.1 规格字段：energy / self_confidence / connection_reliability / familiarity /
target_sentence_length / target_paragraphs / punctuation_variety / pending_agenda /
highest_pe_edge / 主观兴趣 / 时钟数值 / discourse_act / discourse_trail / 技能与工具清单。

情绪分离（用户规格）：perceived_user_emotion（用户现在什么情绪）与
self_emotion_state（她自己现在什么情绪）分开给出，emotion_expression_style
由规则根据两者差异生成（结构化枚举，非硬编码话术）。

后端零静态输出：本包只含数值与结构化数据，不含任何面向用户的句子。
"""

# 表达风格枚举 → 语气基调指引（结构化枚举说明，非话术模板）
STYLE_HINTS = {
    "concerned_support": "关切但不代入：接住对方的情绪，保持自己的稳定，表达支持而不是跟着难过",
    "empathic": "共情同频：语气与对方同步，但始终用自己的话说",
    "alert": "警觉克制：句子短，先观察确认，不急着表态",
    "subdued": "低落克制：短句、留白，不装没事也不倒苦水",
    "neutral_support": "中性支持：平稳在场，不表演情绪",
}


def _compact_latent(x) -> dict:
    """静默规划产物压缩：只留她"在想什么"，不带记账字段。"""
    if not isinstance(x, dict):
        return {"raw": str(x)[:40]}
    return {k: x.get(k) for k in ("action", "edge", "topic", "G") if x.get(k) is not None}


def build_generation_params(state: dict, decision: dict | None = None,
                            emotion: dict | None = None) -> dict:
    """把常驻状态快照 + 决策 + 情绪感知编译成数值参数包。"""
    b = max(0.0, min(1.0, float(state.get("budget", 0.7))))
    emo = emotion or {}
    dec = decision or {}
    # 策略层（asdf 批4）：状态 → 5 个连续表达倾向 + 内心戏（决策算过就直接用）
    from app.config import settings as _settings
    tend = dec.get("expression_tendencies") if _settings.strategy_enabled else None
    inner_voice = dec.get("inner_voice") if _settings.strategy_enabled else None
    if _settings.strategy_enabled and not tend:
        try:
            from app.decisions.strategy import (derive_expression_tendencies,
                                                tendency_to_inner_voice)
            tend = derive_expression_tendencies(state)
            inner_voice = inner_voice or tendency_to_inner_voice(tend)
        except Exception:
            tend = None
    return {
        # 内稳态/自我/连接（R11′/R13′/R18′ 逐步接管真实值）
        "energy": round(b, 3),
        "self_confidence": round(float(state.get("p_self", 0.85)), 3),
        "connection_reliability": round(float(state.get("connection_reliability", 1.0)), 3),
        "familiarity": round(float(state.get("familiarity", 1.0)), 3),
        # 疲劳光谱（R11′：随 budget 连续退行）
        "target_sentence_length": round(18 + 12 * b, 1),
        "target_paragraphs": 1 + int(2 * b),
        "punctuation_variety": round(0.3 + 0.5 * b, 2),
        # 议程与认知（R12′/R15′ 接入）
        "pending_agenda": list(state.get("pending_agenda") or []),
        "highest_pe_edge": state.get("top_pe_edge"),
        # 主观与时钟（R2/R6 接入）
        "subjective_interest": dict(state.get("subjective") or {}),
        "clock": {"loneliness": round(float(state.get("loneliness", 0.0)), 3),
                  "silent_ticks": int(state.get("silent_ticks", 0))},
        # 话语流（R24 接入）
        "discourse_act": dec.get("discourse_act"),
        "discourse_trail": list(state.get("discourse_trail") or []),
        # 后台念头（静默规划产物）+ 工作记忆 4 槽（Fix 1/2 的另一半：
        # 输入端修好还不够，必须真的送进 prompt，否则 LLM 看不到）
        "latent_intentions": [_compact_latent(x)
                              for x in (state.get("latent_intentions") or [])][-3:],
        "working_memory": [{"slot": w.get("slot"), "type": w.get("wm_type"),
                            "content": w.get("content")}
                           for w in (state.get("working_memory") or [])],
        # 情绪分离：用户感知情绪（观察结果） vs 自身情绪状态（她自己的体验）
        "perceived_user_emotion": {
            "valence": round(float(emo.get("valence", 0.0)), 3),
            "arousal": round(float(emo.get("arousal", 0.4)), 3),
            "dominant": emo.get("emotion_cn"),
            "intensity": round(float(emo.get("intensity") or 0.0), 1),
        },
        "self_emotion_state": {
            "valence": round(float(state.get("valence", 0.0)), 3),
            "arousal": round(float(state.get("arousal", 0.5)), 3),
            "dominant": state.get("dominant") or "平静",
        },
        "emotion_expression_style": emo.get("expression_style") or "neutral_support",
        # 关系状态量 + 策略倾向（asdf 批4）：状态坐标 → 表达倾向 → 内心戏
        "relational_state": {
            "attachment": round(float(state.get("attachment", 0.5)), 3),
            "security": round(float(state.get("security", 0.6)), 3),
            "vulnerability": round(float(state.get("vulnerability", 0.3)), 3),
            "defense_activation": round(float(state.get("defense_activation", 0.0)), 3),
            "curiosity": round(float(state.get("curiosity", 0.5)), 3),
        },
        "expression_tendencies": tend,
        "inner_voice": inner_voice,
        # 行动（决策系统输出）
        "action": dec.get("action"),
    }


def params_to_prompt_block(params: dict) -> str:
    """参数包 → 提示词块（结构标签 + 数值；不含任何固定例句）。

    asdf 批4：额外注入状态量语义坐标 + 表达倾向 + 内心戏 + 节奏字典，
    让 LLM 自己从状态坐标合成说话方式（不写"用户说什么→怎么回"的规则）。
    """
    import json
    body = json.dumps(params, ensure_ascii=False, default=str)
    style = STYLE_HINTS.get(params.get("emotion_expression_style"), STYLE_HINTS["neutral_support"])
    block = (
        "[状态参数]\n"
        f"{body}\n"
        "[参数使用] 依据数值调整措辞：energy 越低，句子必须越短、总回复越短、多留白；"
        "target_sentence_length 是每句字数的硬上限，严格遵守；"
        "self_confidence 低→少用确定口吻；"
        "perceived_user_emotion 是对方此刻的情绪（供理解，不代表你的状态）；"
        "self_emotion_state 才是你自己的情绪，按它说话，不要假装与对方同一种情绪；"
        f"emotion_expression_style={params.get('emotion_expression_style')}，"
        f"语气基调：{style}。其余字段按语义取用，不确定就用中间值。"
    )
    from app.config import settings
    if settings.strategy_enabled and params.get("expression_tendencies"):
        from app.decisions.strategy import (RHYTHM_LEGEND, STATE_AXES_LEGEND,
                                            tendency_to_inner_voice)
        inner = params.get("inner_voice") or tendency_to_inner_voice(
            params["expression_tendencies"])
        block += "\n\n" + "\n\n".join([
            STATE_AXES_LEGEND,
            "[此刻的表达倾向（0~1，由上面状态连续推导；用户说什么都不改变它）]\n"
            + json.dumps(params["expression_tendencies"], ensure_ascii=False),
            "[内心戏]\n" + inner,
            RHYTHM_LEGEND,
        ])
    # 后台念头 + 工作记忆（Fix 1/2 的出口：只有拼进 prompt 才算接上）
    latent = params.get("latent_intentions") or []
    if latent:
        lines = []
        for x in latent[-2:]:
            bit = x.get("topic") or x.get("edge") or ""
            lines.append(f"- 你静默时琢磨的：{bit}"
                         + (f"（{x.get('action')}）" if x.get("action") else ""))
        block += ("\n\n[后台念头] 这些是你在没对话时自己转过的念头，"
                  "话题自然相关时可以提一句，不相关就别硬提：\n" + "\n".join(lines))
    wm = params.get("working_memory") or []
    if wm:
        block += ("\n\n[你手上正拿着的事（工作记忆 4 槽）]\n"
                  + "\n".join(f"- {w.get('type')}：{w.get('content')}" for w in wm))
    return block
