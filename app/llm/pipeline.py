# -*- coding: utf-8 -*-
"""R-1 · 生成流水线钩子（s04 模式移植）。

把生成链路里的后置环节注册成钩子，替代 _chat_core 里的硬编码串联：
- user_prompt_submit：用户提交（留痕）
- pre_generate：生成前（A 检索优先 / B 加权上下文组装）
- post_generate：生成后（cohesion → fidelity → 情绪一致性）
- pre_tool_use：工具执行前（R-2 权限三闸；返回非 None 即阻断）
- post_tool_use：工具执行后（留痕）
- stop：本轮收尾（滚动摘要 / PE 消减 / chat_done 全量日志）

每个钩子每次执行都写 life_log 事件（point/name/ran）——「底层没生效感」的
对账出口：任何环节跑没跑，日志直接可见。钩子可用 settings 开关按名禁用。
"""
import inspect

from app.config import settings
from app.logging_setup import get_logger, log_event

log = get_logger("llm.pipeline")

HOOK_POINTS = ("user_prompt_submit", "pre_generate", "post_generate",
               "pre_tool_use", "post_tool_use", "stop")

_registry: dict[str, list[tuple[str, object]]] = {p: [] for p in HOOK_POINTS}


def register(point: str, name: str, fn) -> None:
    """注册钩子：fn(ctx) -> None；pre_tool_use 的 fn 返回 str|None（阻断原因）。"""
    if point not in HOOK_POINTS:
        raise ValueError(f"未知钩子点：{point}")
    _registry[point].append((name, fn))
    log.info("流水线钩子已注册：%s@%s", name, point)


def hook_disabled(name: str) -> bool:
    """settings.pipeline_hooks_disabled（逗号分隔）按名禁用钩子。"""
    disabled = {x.strip() for x in (settings.pipeline_hooks_disabled or "").split(",")
                if x.strip()}
    return name in disabled


def trigger(point: str, ctx: dict) -> list:
    """依次触发某钩子点的全部回调；pre_tool_use 任一返回非 None 即阻断。"""
    results = []
    for name, fn in _registry.get(point, []):
        if hook_disabled(name):
            log_event("hook", point=point, name=name, ran=False,
                      msg=f"钩子 {name}@{point} 被禁用（跳过）")
            continue
        try:
            r = fn(ctx)
        except Exception:
            log.exception("钩子失败：%s@%s", name, point)
            r = None
        log_event("hook", point=point, name=name, ran=True,
                  result_type=type(r).__name__ if r is not None else None,
                  msg=f"钩子执行：{name}@{point}")
        results.append((name, r))
        if point == "pre_tool_use" and r:
            return results   # 权限阻断：立即停止后续钩子
    return results


async def trigger_async(point: str, ctx: dict) -> list:
    """异步版 trigger：钩子返回值若是协程则 await（post_generate 等 async 环节）。"""
    results = []
    for name, fn in _registry.get(point, []):
        if hook_disabled(name):
            log_event("hook", point=point, name=name, ran=False,
                      msg=f"钩子 {name}@{point} 被禁用（跳过）")
            continue
        try:
            r = fn(ctx)
            if inspect.isawaitable(r):
                r = await r
        except Exception:
            log.exception("钩子失败：%s@%s", name, point)
            r = None
        log_event("hook", point=point, name=name, ran=True,
                  result_type=type(r).__name__ if r is not None else None,
                  msg=f"钩子执行：{name}@{point}")
        results.append((name, r))
    return results


def reset() -> None:
    """清空注册（测试用）。"""
    for p in HOOK_POINTS:
        _registry[p] = []
