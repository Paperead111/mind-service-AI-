# -*- coding: utf-8 -*-
"""S-1 · 子代理（subagent 模式移植）：隔离上下文的有界任务执行者。

- 每个子代理拿到独立消息列表（不共享主对话上下文），最多 max_rounds 轮，
  只把最终文本返回给主上下文
- 可带工具（复用同一套 skills 工具 + R-2 权限闸）
- learning 子代理接入七步学习闭环（run_learning 的双源查询在隔离上下文完成）
- 每次运行写 life_log（subagent 事件）
"""
import asyncio

from app.config import settings
from app.db import Database, db
from app.llm.client import DeepSeekClient
from app.logging_setup import get_logger, log_event

log = get_logger("agents")

# 子代理角色提示（内部提示词，只进 LLM 上下文，不是她的输出文本）
AGENT_PROMPTS = {
    "general": "你是「她」的延伸子代理：独立完成交办的小任务，"
               "最后只给最终结论，不汇报过程。",
    "learning": "你是学习子代理：围绕给定主题给出准确、克制的要点，"
                "不确定就明说不确定，绝不编造。只输出要点本身。",
    "memory_scan": "你是记忆整理子代理：从给出的材料里提取值得长期记住的"
                   "事实、对方的偏好和承诺，逐条列出，只输出条目。",
    "planner": "你是规划子代理：把目标拆成可执行的步骤清单，"
               "标注每步的完成判据，只输出清单。",
}

DEFAULT_MAX_ROUNDS = 3
MAX_OUT_CHARS = 2000


async def run_subagent(name: str, prompt: str, llm,
                       max_rounds: int = DEFAULT_MAX_ROUNDS,
                       tools: list | None = None,
                       temperature: float | None = None,
                       persona_prompt: str | None = None) -> str:
    """隔离上下文跑一个子代理，返回最终文本（截断到 MAX_OUT_CHARS）。

    persona_prompt：测试/复用时可注入人格提示，默认读 PersonaLayer。
    """
    if not settings.subagent_enabled:
        return ""
    name = name if name in AGENT_PROMPTS else "general"
    system = AGENT_PROMPTS[name]
    try:
        if persona_prompt is None:
            from app.persona.layer import PersonaLayer
            persona_prompt = PersonaLayer().system_prompt()
        system = persona_prompt + "\n\n" + system
    except Exception:
        pass
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": prompt}]
    try:
        if tools:
            def _execute(fn_name, args):
                from app.skills.loader import dispatch_tool
                return dispatch_tool(fn_name, args, db)

            async def execute(fn_name, args):
                loop = asyncio.get_running_loop()
                return await loop.run_in_executor(None, _execute, fn_name, args)

            out = await llm.chat_with_tools(
                messages, tools, execute,
                max_rounds=max(1, min(max_rounds, settings.subagent_max_rounds)),
                temperature=temperature)
        else:
            out = await llm.chat(messages, temperature=temperature)
    except Exception as exc:
        log.warning("子代理失败：%s@%s：%s", name, prompt[:40], exc)
        return ""
    out = (out or "").strip()[:MAX_OUT_CHARS]
    log_event("subagent", name=name, prompt_chars=len(prompt),
              out_chars=len(out), tools=bool(tools),
              msg=f"子代理完成：{name}（{len(prompt)}→{len(out)} 字）")
    return out


def run_subagent_sync(name: str, prompt: str, max_rounds: int = DEFAULT_MAX_ROUNDS,
                      database: Database | None = None) -> str:
    """同步入口（内置工具 subagent 用）：独立 client + 独立事件循环。"""
    if not settings.subagent_enabled:
        return "（子代理系统未启用）"
    client = DeepSeekClient()
    try:
        return asyncio.run(run_subagent(name, prompt, client,
                                        max_rounds=max_rounds))
    except Exception as exc:
        log.warning("子代理同步执行失败：%s", exc)
        return f"（子代理执行失败：{exc}）"
    finally:
        try:
            asyncio.run(client.close())
        except Exception:
            pass
