"""人格层：给聊天拼系统提示词 + 回复自检。

- system_prompt()：原则 + 锚点 + 风格 + 禁语 + 模型补偿 → 注入每次 LLM 调用
- selfcheck()：回复发出前的规则自检（禁语/句式禁忌/长句），P4 输出层与主动系统复用
- injection()：8 步启动注入
"""
import re

from app.config import settings
from app.persona.inject import build_injection
from app.persona.loader import Persona, load_persona
from app.principles import principles_text


def _render_groups(groups: dict) -> str:
    """情境反应组渲染：### 标题 + 逐条规则（纯结构化拼装，无硬编码句子）。"""
    lines: list[str] = []
    for title, items in groups.items():
        lines.append(f"### {title}")
        lines.extend(f"- {x}" for x in items)
    return "\n".join(lines)


class PersonaLayer:
    def __init__(self, persona: Persona | None = None):
        self.persona = persona or load_persona()

    def reload(self, persona_id: str | None = None) -> Persona:
        self.persona = load_persona(persona_id)
        return self.persona

    def system_prompt(self, model_id: str | None = None) -> str:
        model = model_id or settings.model_id
        p = self.persona
        tuning = p.tuning_for(model)
        # 优先级（用户定）：情感逻辑 > 说话风格 > 锚点层 > 原则。
        # 渲染顺序 = 优先级顺序：最先出现的层权重最高。
        parts: list[str] = []
        if p.voice.affect_logic:
            parts.append(
                "## 情感逻辑（情境反应；与任何其他层冲突时，最先听本层）\n"
                + _render_groups(p.voice.affect_logic))
        if p.voice.relationship_behavior:
            parts.append(
                "## 关系行为（关系情境下怎么做）\n"
                + _render_groups(p.voice.relationship_behavior))
        parts += [
            "## 说话规则",
            f"- 一句话不超过 {p.voice.short_sentence_max_chars} 字",
            *[f"- {r}" for r in p.voice.tone_rules],
            *[f"- {r}" for r in p.voice.texture_rules],
            *[f"- 句式禁忌：{b}" for b in p.voice.banned_sentence_patterns],
            "- 口语优先：" + "；".join(f"{k}→{v}" for k, v in p.voice.colloquial_replacements.items()),
            *[f"- {e}" for e in p.voice.emotion_layer],
            p.identity,
            "## 原则（兜底宪法，常驻）\n" + principles_text(),
        ]
        if p.voice.paragraph_rules:
            parts.append("## 输出格式（必须遵守）\n" + "\n".join(f"- {r}" for r in p.voice.paragraph_rules))
        if p.voice.anti_repetition:
            parts.append("## 防重复\n- 不重复你最近说过的话；每次回应换一种说法，不要照搬任何例句")
        if p.no_go:
            parts.append("## 禁语（出现任何一条 = 不合格）\n" + "\n".join(f"- {g}" for g in p.no_go))
        if tuning:
            parts.append(
                "## 模型补偿（当前模型的毛病与处方）\n"
                + "需要增强：\n"
                + "\n".join(f"- {x}" for x in tuning.enhance)
                + "\n需要抑制：\n"
                + "\n".join(f"- {x}" for x in tuning.suppress)
                + "\n启动自检（每次会话重复三遍）：\n"
                + "\n".join(f"- {x}" for x in tuning.self_checks)
            )
        return "\n\n".join(parts)

    def selfcheck(self, text: str) -> list[str]:
        """回复自检：返回问题列表；空列表 = 通过。"""
        issues: list[str] = []
        p = self.persona
        for g in p.no_go:
            if g in text:
                issues.append(f"禁语：{g}")
        for b in p.voice.banned_sentence_patterns:
            if b in text:
                issues.append(f"句式禁忌：{b}")
        # 长句检查：按句末/逗号切分，超长即提示
        for seg in re.split(r"[。！？!?；;\n，、：:]+", text):
            seg = seg.strip()
            if len(seg) > p.voice.short_sentence_max_chars:
                issues.append(f"长句（{len(seg)} 字）：{seg[:15]}…")
        return issues

    def injection(
        self,
        model_id: str | None = None,
        relationship: dict | None = None,
        emotion: dict | None = None,
        session_count: int | None = None,
        history_summary: str | None = None,
    ) -> str:
        return build_injection(
            self.persona,
            model_id or settings.model_id,
            relationship=relationship,
            emotion=emotion,
            session_count=session_count,
            history_summary=history_summary,
        )
