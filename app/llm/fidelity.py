# -*- coding: utf-8 -*-
"""C · 人格保真层（ash「persona fidelity layer」的 API 形态移植）。

API 摸不到 logits，退而求其次：
1. 规则预筛（零成本）：回复命中禁语/句式禁忌/失衡引号/超长句 → 疑似漂移
2. LLM 裁判（疑似才花一次调用）：按人格材料给回复打"人格偏离分" 1~5
3. 分数 < 阈值或裁定 rewrite → 带纠正指令重生成一次（每轮最多一次）
分数与修正全程留痕，长期统计反哺模型补偿表。
"""
from app.config import settings
from app.logging_setup import get_logger, log_event

log = get_logger("llm.fidelity")

JUDGE_PROMPT = (
    "你是人格保真裁判。对照人格材料，给下面的回复打「人格偏离分」：\n"
    "5=完全是她的声音；4=基本像；3=平庸但不算错；2=跑偏；1=完全不像她。\n"
    '只输出 JSON：{"score": 1-5 数字, "issues": 问题列表, "verdict": "keep"或"rewrite"}。'
)


def rule_screen(reply: str, persona) -> bool:
    """规则预筛：命中任一条 → 需要裁判。零成本。"""
    text = reply or ""
    if not text.strip():
        return True
    for g in (persona.persona.no_go or []):
        if g in text:
            return True
    for b in (persona.persona.voice.banned_sentence_patterns or []):
        if b in text:
            return True
    if text.count('"') % 2 == 1:
        return True
    import re
    for seg in re.split(r"[。！？!?；;\n，、：:]+", text):
        if len(seg.strip()) > persona.persona.voice.short_sentence_max_chars + 10:
            return True
    return False


async def judge_fidelity(reply: str, user_text: str, persona, llm) -> dict:
    """LLM 裁判：返回 {score, issues, verdict, raw}。失败时视为通过（不卡主链路）。"""
    identity = (persona.persona.identity or "")[:600]
    try:
        content = await llm.chat_json(
            [{"role": "system", "content": JUDGE_PROMPT + "\n\n人格材料：\n" + identity},
             {"role": "user", "content": f"对方的话：{user_text[:200]}\n她的回复：{reply[:500]}"}],
            temperature=0.2, max_tokens=600)
        score = float(content.get("score", 5))
        return {"score": round(min(5.0, max(1.0, score)), 1),
                "issues": content.get("issues") or [],
                "verdict": content.get("verdict", "keep")}
    except Exception as exc:
        log.warning("人格裁判失败，视为通过：%s", exc)
        return {"score": 5.0, "issues": [], "verdict": "keep"}


def needs_regeneration(judge: dict) -> bool:
    return judge["verdict"] == "rewrite" or judge["score"] < settings.fidelity_min_score


NEGATIVE_TONE_WORDS = ("难过", "伤心", "崩溃", "绝望", "愤怒", "生气", "讨厌",
                       "害怕", "烦死", "糟透了")


def emotion_consistency_check(reply: str, self_state: dict) -> list[str]:
    """情绪表达一致性（词库级、零 LLM）：自身明显积极却输出重度负面词 → 疑似跑偏。

    只做「正向自身 + 负向表达」的单向检查，词表来自情绪系统关键词（数据），
    不违反零静态输出。
    """
    if (self_state or {}).get("valence", 0) <= 0.3:
        return []
    hits = [w for w in NEGATIVE_TONE_WORDS if w in (reply or "")]
    if len(hits) >= 2:
        return [f"情绪基调不一致：自身积极却输出负面词 {('、'.join(hits))}"]
    return []


# 撒娇/软语气标记（策略一致性用）：状态在防御/拉扯时不该出现这些词
SOFT_TONE_WORDS = ("人家", "嘛～", "好叭", "呀～", "嘻嘻", "～", "呜呜", "抱抱")

# 半截话/留白标记：最拉扯时回复里应出现（RHYTHM_LEGEND 从"建议"变成硬约束）
RHYTHM_MARKERS = ("……", "…", "...", "——")


def rhythm_consistency_check(reply: str, tendencies: dict | None) -> list[str]:
    """节奏正向校验（asdf 隐患4）：最拉扯时该有省略号/半截话，没有就算未达标。

    - tension ≥0.7 且 intensity ≥0.7（最拉扯）→ 回复里至少 1 个省略号/破折号，
      或以逗号/顿号结尾（半截话）
    - 返回问题列表；调用方据此强制重生成一次（与"不该软时软"的反向检查对称）
    """
    t = tendencies or {}
    if float(t.get("tension", 0.5)) < 0.7 or float(t.get("intensity", 0.5)) < 0.7:
        return []
    text = (reply or "").strip()
    if not text:
        return []
    if any(m in text for m in RHYTHM_MARKERS):
        return []
    if text[-1] not in "。！？!?…":
        return []      # 半截话：整句没收尾（说到一半停住）
    return ["节奏未达标：张力与浓度都高时，回复里该有省略号或半截话"]


def strategy_consistency_check(reply: str, tendencies: dict | None) -> list[str]:
    """策略一致性（asdf 批4）：状态说防御/拉扯，输出却在撒娇卖乖 → 不一致。

    - tension ≥0.7（拉扯）或 openness ≤0.25（防备）时，软语气标记 ≥1 个即报警
    - 这是"策略说防御、输出在撒娇"的兜底检查（零 LLM）
    """
    t = tendencies or {}
    tense = float(t.get("tension", 0.5)) >= 0.7
    closed = float(t.get("openness", 0.5)) <= 0.25
    if not (tense or closed):
        return []
    hits = [w for w in SOFT_TONE_WORDS if w in (reply or "")]
    if hits:
        why = "张力高" if tense else "敞开度低"
        return [f"策略不一致：{why}却用软语气 {('、'.join(hits[:3]))}"]
    return []


def correction_note(judge: dict) -> str:
    issues = "、".join((judge.get("issues") or [])[:3])
    return (f"[人格修正] 上一版被裁判判定偏离了她的声音（分 {judge['score']}/5"
            + (f"，问题：{issues}" if issues else "")
            + "）。重写一版：更口语、更短、更像她，别解释，只给正文。")
