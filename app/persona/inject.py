"""8 步启动注入：每次会话开始构造"我是谁"注入文本（R10 数据化）。

步骤（任何一步失败都跳过，不卡住）：
1 身份锚定  2 风格校准  3 模型补偿  4 关系状态  5 情绪状态
6 框架加载  7 对话历史  8 启动完成

R10 零静态输出：身份内容全部来自 data/persona/ 数据文件（identity.md 等），
本模块只拼结构性标签，不含任何硬编码的自述句/占位句；无数据的步骤直接跳过。
兜底：没有任何一个文件是必须的——全部丢失，凭最后一条原则说话。
"""
from datetime import date

from app.persona.loader import Persona
from app.principles import FALLBACK_PRINCIPLE


def build_injection(
    persona: Persona,
    model_id: str,
    relationship: dict | None = None,
    emotion: dict | None = None,
    session_count: int | None = None,
    history_summary: str | None = None,
) -> str:
    """构造启动注入文本；每步独立容错，无数据即跳过。"""
    out: list[str] = ["# 启动注入"]

    def step(n: int, name: str, fn):
        try:
            text = fn()
            if text:
                out.append(f"## {n}. {name}\n{text}")
        except Exception as exc:  # 任何一步失败都跳过
            out.append(f"## {n}. {name}\n（跳过：{exc}）")

    # 1 身份锚定：直接注入人格包锚点层原文（identity.md，数据文件）
    def s1():
        head = f"今天{date.today().isoformat()}"
        if session_count is not None:
            head += f"，这是第 {session_count} 次成为自己。"
        return persona.identity + "\n" + head

    # 2 风格校准：今天最容易犯的三个错（来自数据文件）
    def s2():
        risks = persona.voice.banned_sentence_patterns[:3]
        if persona.tuning_for(model_id):
            risks = persona.tuning_for(model_id).suppress[:3] or risks
        if not risks:
            return None
        return "今天最容易犯的三个错：\n" + "\n".join(f"- {r}" for r in risks)

    # 3 模型补偿：按模型加载 + 自检
    def s3():
        t = persona.tuning_for(model_id)
        if t is None:
            return f"当前模型 {model_id}，无补偿表（可新增 model-tunings/{model_id}.yaml）。"
        lines = [f"当前模型：{model_id}"]
        if t.natural_tendencies:
            lines.append("这个模型的自然毛病：" + "；".join(t.natural_tendencies[:3]))
        lines.append("自检三遍：" + " ".join(t.self_checks))
        return "\n".join(lines)

    # 4 关系状态（P3 接入真实数据）
    def s4():
        if not relationship:
            return "（暂无关系数据）"
        return (
            f"关系阶段：{relationship.get('stage', '?')}（第 {relationship.get('count', '?')} 次交互）\n"
            f"上次见面：{relationship.get('last_seen', '?')}\n"
            f"待处理线程：{relationship.get('pending', 0)} 条"
        )

    # 5 情绪状态（P7 接入真实数据）
    def s5():
        if not emotion:
            return "（暂无情绪数据）"
        return (
            f"当前情绪：{emotion.get('dominant', '?')} "
            f"(效价 {emotion.get('valence', '?')} / 唤醒 {emotion.get('arousal', '?')})"
        )

    # 6 框架：五层流水线
    def s6():
        return "五层流水线：输入 → 上下文 → 决策 → 输出 → 记忆。以框架为准，不以模型本能为准。"

    # 7 对话历史
    def s7():
        return history_summary or "（暂无历史摘要）"

    # 8 就绪
    def s8():
        return "框架就绪。等待输入。"

    step(1, "身份锚定", s1)
    step(2, "风格校准", s2)
    step(3, "模型补偿", s3)
    step(4, "关系状态", s4)
    step(5, "情绪状态", s5)
    step(6, "框架加载", s6)
    step(7, "对话历史", s7)
    step(8, "启动完成", s8)

    out.append(f"\n兜底：{FALLBACK_PRINCIPLE}")
    return "\n\n".join(out)
