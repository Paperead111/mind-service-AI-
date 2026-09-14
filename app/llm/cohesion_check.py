"""生成后校验器（R24，纯规则零 LLM）。

- 回指检测："也/同样/一样" 无近 2 轮真实回指对象 → 删词或整句
- 句间衔接：第 2 句无过渡词（且非补充定义）→ 句号改逗号 + 从词库插入过渡词
- 指代歧义："那个/这/其/它" 无指代 → 替换为话题名
- 禁止零衔接"A。B。"并置
"""
import re

from app.discourse.flow import (ELABORATION_OPENINGS, DiscourseFlow, TRANSITIONS)
from app.logging_setup import get_logger, log_event

log = get_logger("discourse.cohesion")

ANAPHORA_WORDS = ("也", "同样", "一样")
AMBIGUOUS_PRONOUNS = ("那个", "这个", "其", "它", "这")
SENT_SPLIT = re.compile(r"[。！？!?]")
TRANSITION_START = tuple(TRANSITIONS)
# 常见句首连接词（第二句已自带衔接 → 不插过渡词）
CONNECTIVE_STARTS = ("但", "可", "不过", "而且", "所以", "因为", "然后", "其实",
                     "就是", "另外", "还有", "再说")
QUESTION_MARKS = ("吗", "呢", "？", "?", "什么", "怎么", "为什么", "哪", "几")


def has_antecedent(text: str, trail: list[dict]) -> bool:
    """近 2 轮轨迹里存在真实回指对象（话题名或与当前句主语重叠）。"""
    recent = [t.get("topic") for t in trail[-2:] if t.get("topic")]
    return any(t and (t in text or _overlap(t, text) > 0.15) for t in recent)


def _overlap(a: str, b: str) -> float:
    ta = {a[i:i + 2] for i in range(len(a) - 1)} | set(a)
    tb = {b[i:i + 2] for i in range(len(b) - 1)} | set(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _strip_lead_punct(s: str) -> str:
    return re.sub(r"^[\s，。！？、；：…—]+", "", s)


def cohesion_check(reply: str, trail: list[dict] | None = None,
                   topic: str | None = None,
                   tendencies: dict | None = None,
                   rewrite: bool | None = None) -> tuple[str, list[str]]:
    """话语流后置校验：返回 (文本, 问题列表)。零 LLM。

    **默认只检测、不修改**（asdf 裁定：废除"强行插词/标点替换"的工程硬拼，
    改为后置质量检测；不合格交给重生成或后续版本处理）——
    可用 settings.cohesion_rewrite_enabled / 参数 rewrite=True 临时恢复改写行为。

    检测模式唯一保留的改动是"孤立引号剥除"（渲染级安全，不是措辞缝合）。

    tendencies（asdf 批4）：情绪浓度高时不算"零衔接"——
    情绪性断裂是她此刻应有的节奏，不该被规则抚平。
    """
    trail = trail or []
    if rewrite is None:
        from app.config import settings
        rewrite = settings.cohesion_rewrite_enabled
    intensity_high = float((tendencies or {}).get("intensity", 0.0)) >= 0.7
    issues: list[str] = []
    text = reply or ""
    if not text.strip():
        return text, issues

    # 0 引号防护：孤立引号剥除（安全动作，两种模式都做）；含引号输出不做句级重构
    has_quotes = any(q in text for q in ('"', '「', '」', '『', '』'))
    if text.count('"') % 2 == 1:
        text = text.replace('"', "")
        issues.append("引号失衡：剥除孤立引号")
        has_quotes = False

    # 1 回指检测：无对象 → 报告（rewrite 模式下才删词）
    protected: dict[str, str] = {}
    for i, phrase in enumerate(("也就是说", "就是说", "同样地")):
        token = f"\x00P{i}\x00"
        if phrase in text:
            text = text.replace(phrase, token)
            protected[token] = phrase
    for w in ANAPHORA_WORDS:
        if w in text and not has_antecedent(text, trail) and not topic:
            if rewrite:
                text = text.replace(w, "")
                issues.append(f"回指无对象：删「{w}」")
            else:
                issues.append(f"回指无对象：「{w}」没有指代对象")
    for token, phrase in protected.items():
        text = text.replace(token, phrase)

    # 2/4 句间衔接 + 禁止零衔接并置
    sents = [s.strip() for s in SENT_SPLIT.split(text) if s.strip()]
    if has_quotes:
        # 平衡引号：把以引号开头的碎片并回上一句（防切进引号内二次破坏）
        merged: list[str] = []
        for s in sents:
            if merged and (s.startswith(('"', '」', '』'))):
                merged[-1] += "。" + s
            else:
                merged.append(s)
        sents = merged
    if len(sents) >= 2:
        second = _strip_lead_punct(sents[1])
        # 插入防护（修复"换句话说"硬塞进问句/重复插入）：
        # - 第二句是问句 → 不插
        # - 第二句过短（碎片）→ 不插
        # - 第二句已有连接词/代词开头 → 不插
        # - 选中的过渡词已在文中出现 → 不插（防二次插入）
        tw = DiscourseFlow().pick_transition(text)
        if second and not intensity_high \
                and not second.startswith(TRANSITION_START) \
                and not second.startswith(tuple(ELABORATION_OPENINGS)) \
                and not second.startswith(CONNECTIVE_STARTS) \
                and not any(q in second for q in QUESTION_MARKS) \
                and len(second) >= 4:
            if rewrite:
                # 句号改逗号 + 插入过渡词（从词库确定性选取）
                rest = "。".join(sents[2:])
                text = sents[0] + "，" + tw + second
                text += ("。" + rest) if rest else "。"
                issues.append(f"零衔接并置：插入过渡词「{tw}」+句号改逗号")
            else:
                issues.append("零衔接并置：两句之间没有衔接")

    # 3 指代歧义：无指代 → 报告（rewrite 模式下才替换为话题名）
    # 话题健康校验：垃圾话题（整句问句/超长）不做处理（修复"你知道你叫什么吗"注入）
    topic_ok = bool(topic) and len(topic) <= 16 \
        and not any(q in topic for q in QUESTION_MARKS)
    if topic_ok and not has_quotes:
        for p in AMBIGUOUS_PRONOUNS:
            if p in text and topic not in text:
                if rewrite:
                    text = text.replace(p, topic)
                    issues.append(f"指代歧义：「{p}」→「{topic}」")
                else:
                    issues.append(f"指代歧义：「{p}」没交代清楚")

    if issues:
        log_event("cohesion_fix", issues=issues,
                  msg=f"话语流后校验修正 {len(issues)} 处")
    return text, issues
