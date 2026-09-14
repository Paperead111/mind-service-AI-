"""基础 API：/v1/chat（P1 最小闭环）。

决策流水线、人格容器等在 P2–P4 接入，届时本路由改为走流水线引擎。
"""
import asyncio
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from app.cognition.boundaries import (answered_correctly, boundary_check,
                                      corrected, list_all)
from app.cognition.learn import (discover, mark_reviewed, review_due,
                                 run_learning)
from app.cognition.network import neighbors, stats as graph_stats
from app.config import DB_PATH, LOG_DIR, settings
from app.db import db
from app.decisions.drives import DriveSystem
from app.decisions.engine import DecisionEngine
from app.decisions.simulate import record_outcome
from app.emotion.clock import clock_summary
from app.emotion.state import EmotionSystem
from app.identity.beliefs import (confirm as belief_confirm, list_beliefs,
                                  propose as belief_propose,
                                  rollback as belief_rollback)
from app.llm.client import DeepSeekClient, LLMError
from app.llm import pipeline
from app.logging_setup import get_logger, log_event
from app.memory.compact import weekly_compaction
from app.memory.recall import recall
from app.memory.store import MemoryStore
from app.persona.layer import PersonaLayer
from app.proactive.engine import apply_feedback
from app.proactive.settings import get_setting, set_setting
from app.service.tasks import TaskService
from app.service.ws import WSManager

TZ = ZoneInfo("Asia/Shanghai")

log = get_logger("api")

router = APIRouter(prefix="/v1")
client = DeepSeekClient()
persona = PersonaLayer()
store = MemoryStore(db)
engine = DecisionEngine(db, persona=persona, llm=client)
drives = DriveSystem(db)
emotion = EmotionSystem(db)
ws_manager = WSManager()
tasks_service = TaskService(process=None)  # 处理器在模块底部绑定（避免未定义引用）


# ================= R-1 流水线内置钩子注册（模块级一次） =================
# 后置链路不再硬编码串联：cohesion → fidelity 是 post_generate 钩子，
# 「近期对话防重复注入」是 pre_generate 钩子（可经 settings 按名禁用）。

def _hook_recent_context_inject(ctx: dict) -> None:
    """pre_generate：把近期自己说过的话注入上下文（防自我重复）。
    禁用方式：settings.pipeline_hooks_disabled = "recent_context_inject"。"""
    recent = db.conn().execute(
        "SELECT content FROM conversations WHERE role='assistant'"
        " AND is_degraded=0 ORDER BY ts DESC LIMIT 8").fetchall()
    clean_recent = [r["content"][:60] for r in recent
                    if len((r["content"] or "").strip()) >= 6
                    and (r["content"] or "").count('"') % 2 == 0
                    and "，只是" not in (r["content"] or "")]
    if clean_recent:
        ctx["extra_ctx"].append("[避免重复] 你最近说过这些话，不要重复原话：\n"
                                + "\n".join(f"- {c}" for c in clean_recent[:3]))


def _hook_todos_board_inject(ctx: dict) -> None:
    """pre_generate（M-1）：有待办时注入轻量清单；满 3 轮未动附提醒。"""
    from app.service.todos import TodoBoard
    board = TodoBoard()
    pending = board.pending()
    if not pending:
        return
    items = "；".join(t["content"][:24] for t in pending[:5])
    ctx["extra_ctx"].append(
        f"[待办] 未完成 {len(pending)} 件：{items}"
        "（用 todo_write 工具更新状态）")
    reminder = board.reminder_if_due()
    if reminder:
        ctx["extra_ctx"].append(f"[待办提醒] {reminder}")


def _hook_goal_hint_extract(ctx: dict) -> None:
    """user_prompt_submit（M-3）：从用户话里抽目标线索，≥2 次自动生成提案。"""
    try:
        from app.goals.extract import record_hint
        record_hint(ctx["message"], db)
    except Exception:
        pass


def _hook_goal_proposal_surface(ctx: dict) -> None:
    """pre_generate（M-3）：有待确认的目标提案时，提示她可以自然地问一次。"""
    try:
        from app.goals.extract import pending_proposals
        ps = pending_proposals(db)
        if ps:
            first = (ps[0]["proposed_goal"] or ps[0]["hint"])[:30]
            ctx["extra_ctx"].append(
                f"[目标发现] 对方最近反复提到想「{first}」。"
                "如果话题自然相关，可以问一句是否要正式立为目标；不要强推。")
    except Exception:
        pass


def _hook_alert_surface(ctx: dict) -> None:
    """pre_generate（S-2/S-3）：定时提醒/目标空转提醒浮现进本轮上下文（读后即清）。"""
    import json as _json
    from app.proactive.settings import get_setting, set_setting
    alerts: list[str] = []
    try:
        raw = get_setting("cron_alert", db) or ""
        if raw:
            for t in _json.loads(raw):
                alerts.append(f"[定时提醒响了] 你之前答应要提醒：{t}。现在自然地提。")
        set_setting("cron_alert", "", db)
    except Exception:
        pass
    try:
        raw = get_setting("goal_idle_alert", db) or ""
        if raw:
            for g in _json.loads(raw):
                alerts.append(f"[目标] 「{g['content']}」已经 {g['idle_hours']} 小时"
                              "没进展了。如果对方现在方便，可以推进一步；不自然就不提。")
        set_setting("goal_idle_alert", "", db)
    except Exception:
        pass
    try:
        raw = get_setting("persona_change_alert", db) or ""
        if raw:
            d = _json.loads(raw)
            alerts.append(
                f"[治理提醒] 你的锚点文件 identity.md 在你上次醒来后被改动过"
                f"（指纹 {d.get('prev')} → {d.get('new')}）。按你的规矩："
                "变更已记录，你需要找机会自然告知对方这件事；不要说教，不展开技术细节。")
        set_setting("persona_change_alert", "", db)
    except Exception:
        pass
    if alerts:
        ctx["extra_ctx"].extend(alerts)


def _hook_cohesion(ctx: dict) -> None:
    """post_generate：回指/过渡词/指代歧义校验（纯规则），原地修正 reply。"""
    from app.discourse.flow import discourse
    from app.llm.cohesion_check import cohesion_check
    tend = (ctx.get("decision") or {}).get("expression_tendencies")
    reply, issues = cohesion_check(ctx["reply"], ctx["trail"],
                                   discourse.current_topic(), tendencies=tend)
    ctx["reply"] = reply
    ctx["decision"]["cohesion_issues"] = issues


async def _hook_fidelity(ctx: dict) -> None:
    """post_generate：人格保真（规则预筛 → LLM 裁判 → 必要时重生成一次）。"""
    if not (settings.fidelity_enabled and client.configured):
        return
    from app.llm.fidelity import (correction_note, emotion_consistency_check,
                                  judge_fidelity, needs_regeneration,
                                  rhythm_consistency_check, rule_screen,
                                  strategy_consistency_check)
    tendencies = (ctx.get("decision") or {}).get("expression_tendencies")
    tone_issues = emotion_consistency_check(ctx["reply"], ctx["snap"])
    tone_issues += strategy_consistency_check(ctx["reply"], tendencies)
    # 节奏硬约束（asdf 隐患4）：该拉扯时没拉扯 → 未达标，强制重生成一次
    rhythm_issues = rhythm_consistency_check(ctx["reply"], tendencies)
    # 话语流零衔接（asdf 五）：默认只记录；开关打开才推入裁判/重生成
    cohesion_issues = ctx["decision"].get("cohesion_issues") or []
    if settings.cohesion_regen_enabled and cohesion_issues:
        tone_issues += [f"话语流：{i}" for i in cohesion_issues]
    if not (rule_screen(ctx["reply"], persona) or tone_issues or rhythm_issues):
        return
    judge = await judge_fidelity(ctx["reply"], ctx["req"].message, persona, client)
    judge["tone_issues"] = tone_issues
    judge["rhythm_issues"] = rhythm_issues
    ctx["decision"]["fidelity"] = judge
    if needs_regeneration(judge) or rhythm_issues:
        try:
            note = correction_note(judge)
            if rhythm_issues:
                note += ("\n[节奏修正] 你此刻张力与情绪浓度都很高："
                         "允许说出半句就停（用省略号或到一半停住），不要把它说圆。")
            regen_messages = [
                {"role": "system", "content": ctx["gen_sys_prompt"] + "\n" + note},
                *ctx["req"].history,
                {"role": "user", "content": ctx["req"].message},
            ]
            new_reply = await client.chat(regen_messages,
                                          temperature=ctx["temperature"])
            if (new_reply or "").strip():
                from app.discourse.flow import discourse
                from app.llm.cohesion_check import cohesion_check
                ctx["reply"] = new_reply.strip()
                reply2, issues2 = cohesion_check(
                    ctx["reply"], ctx["trail"], discourse.current_topic(),
                    tendencies=tendencies)
                ctx["decision"]["cohesion_issues"] = issues2
                ctx["decision"]["fidelity"]["regenerated"] = True
                # 隐患B：重生成后重跑正向校验；仍不合格只记录不重试（防生成死循环），
                # 日志里能看到"重生成也没救回来"的频率，便于后续调阈值
                left_rhythm = rhythm_consistency_check(ctx["reply"], tendencies)
                if left_rhythm:
                    ctx["decision"]["fidelity"]["rhythm_unresolved"] = True
                    ctx["decision"]["fidelity"]["rhythm_issues_after"] = left_rhythm
                left_tone = strategy_consistency_check(ctx["reply"], tendencies)
                if left_tone:
                    ctx["decision"]["fidelity"]["strategy_unresolved"] = True
        except Exception as exc:
            log.warning("人格保真重生成失败，保留原回复：%s", exc)
    log_event("fidelity", **ctx["decision"]["fidelity"],
              msg=(f"人格保真：{ctx['decision']['fidelity'].get('score')}/5 "
                   f"{'→ 已重生成' if ctx['decision']['fidelity'].get('regenerated') else '→ 保留'}"))


pipeline.register("user_prompt_submit", "goal_hint_extract", _hook_goal_hint_extract)
pipeline.register("pre_generate", "recent_context_inject", _hook_recent_context_inject)
pipeline.register("pre_generate", "todos_board_inject", _hook_todos_board_inject)
pipeline.register("pre_generate", "goal_proposal_surface", _hook_goal_proposal_surface)
pipeline.register("pre_generate", "alert_surface", _hook_alert_surface)
pipeline.register("post_generate", "cohesion", _hook_cohesion)
pipeline.register("post_generate", "fidelity", _hook_fidelity)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)
    history: list[dict] = []  # [{"role":"user|assistant","content":"..."}]
    session_id: str = "local"


class ChatResponse(BaseModel):
    reply: str | None = None
    model_id: str
    decision: dict = {}
    status: str = "ok"          # "ok" | "degraded"（L2 纯状态码，reply=None）


class DegradedSilent(Exception):
    """L2 静默：不生成任何文本，路由层返回纯状态码。"""


def _decision_public(decision: dict) -> dict:
    """对外暴露的决策摘要（透明思考：界面显示"她怎么想的"）。"""
    return {k: decision.get(k) for k in
            ("action", "layer", "input_type", "reason", "rebuttal_color",
             "skill_name", "G", "expected_value", "hypotheses",
             "is_degraded", "discourse_act", "cohesion_issues", "familiarity")
            if decision.get(k) is not None}


async def _compose_view(hook: str) -> str | None:
    """观点接力：基于用户的话接一句"我的观点"（LLM）。"""
    try:
        return await client.chat([
            {"role": "system",
             "content": persona.system_prompt()
             + "\n\n现在基于用户刚才的话接一句你自己的观点或感受。"
             + "不是提问（最多一个轻问句）。不超过3句。要引用他的话里的具体内容。"},
            {"role": "user", "content": f"用户刚才说：{hook}\n接一句你的观点："},
        ], temperature=0.8)
    except LLMError:
        return None


async def _chat_core(req: ChatRequest) -> tuple[str | None, dict]:
    """聊天核心链路：决策→情绪→人格→降级守卫→LLM→观点接力→落库。三路复用。

    返回 (回复文本, 决策记录)。L2 静默时抛 DegradedSilent（reply 恒为 None，
    后端不存在任何面向用户的固定兜底句——R10 零静态输出）。
    """
    import time as _time
    _t0 = _time.time()
    from app.degradation.engine import DegradedError, degradation
    from app.degradation.forest import generate as forest_generate
    from app.life.state import state as cognitive_state

    # 恢复首轮：情绪回退到降级前快照（盲区三）
    degradation.restore_emotion_if_pending()

    # 自主决策系统：每轮必执行（红线/判据/深思），全程留痕
    decision = engine.decide(req.message, req.session_id)
    # R8 判断层：意图/情绪/话题/置信度一次调用（LLM），失败回退纯规则；
    # L1b/L2 期间冻结（盲区三）——情绪只判一次（R3 由 R8 吸收）
    judged = None
    if client.configured and not degradation.emotion_frozen():
        try:
            from app.cognition.judge import judge
            judged = await judge(req.message, db, client)
        except Exception:
            judged = None
    if degradation.emotion_frozen():
        emo = emotion.perceive_frozen(req.message)
    else:
        from app.cognition.judge import judged_to_detect
        emo = emotion.perceive(req.message, detected=judged_to_detect(judged))
    store.log_conversation("user", req.message, session_id=req.session_id,
                           emotion=emo["emotion_cn"], intensity=emo["intensity"] or None)
    pipeline.trigger("user_prompt_submit",
                     {"message": req.message, "session_id": req.session_id,
                      "emotion": emo})
    set_setting("last_user_message_at",
                datetime.now(TZ).isoformat(timespec="seconds"), db)
    # 驱动微调：好奇随对话逐轮升温（自主性随时间显现）
    drives.nudge({"curiosity": 0.05})

    # 常驻状态快照（R19：只读 snapshot 返回值）
    snap = cognitive_state.snapshot()
    snap["connection_reliability"] = degradation.connection_reliability()
    snap["familiarity"] = decision.get("familiarity", 1.0)     # R14′
    snap["pending_agenda"] = decision.get("pending_agenda", [])  # R12′

    # R24 话语流：单一话语焦点 + 意图轨迹（碎片输入默认归入最近未完成话题）
    from app.discourse.flow import discourse
    trail = discourse.trail()
    intent_tag = discourse.classify_intent(req.message, trail)
    decision["discourse_act"] = discourse.choose_act(req.message, decision, snap)
    snap["discourse_trail"] = trail
    new_topic = discourse.current_topic()
    if intent_tag in ("start_topic", "change_topic"):
        # 话题 = 关键词/实体提取，绝不取用户整句（修复"你知道你叫什么吗"当话题）
        from app.discourse.flow import extract_topic
        new_topic = extract_topic(req.message, judged)
    discourse.update_trail(req.message, intent_tag, new_topic, is_degraded=0)
    opening = discourse.opening_constraint(decision["discourse_act"])

    # R2 主观系统：本轮话题兴趣累积
    from app.emotion.subjective import observe_topic
    observe_topic(new_topic, db)

    # 基础温度取配置（0.7）；恢复补偿 +0.2 → 0.9，远离 1.0 的碎裂区（主路径与保真共用）
    temperature = degradation.temp_for(settings.llm_temperature)

    # 拒绝/收束/争取：判定由决策系统做出，话术由她（Key）现场生成，无固定模板
    if decision["action"] in ("REFUSE", "CONTEST", "CLOSING"):
        async def call():
            return await engine.compose_message(decision, req.message)
        try:
            reply = await degradation.guard(req.message, call)
            set_setting("last_llm_success_at",
                        datetime.now(TZ).isoformat(timespec="seconds"), db)
        except DegradedError as de:
            if de.level == "L1b":
                reply = forest_generate(req.message, snap, db)["text"]
                decision["is_degraded"] = 1
            else:
                raise DegradedSilent()
        gen_sys_prompt = persona.system_prompt()
        log.info("决策直答（她自己的话）| action=%s layer=%s",
                 decision["action"], decision["layer"])
    else:
        # ---------- B 分层加权上下文（ash weighted context 移植） ----------
        # 技能名录常驻（R-3 渐进披露：只注入名称+一句话；详情按需调 list_skills 工具）
        sys_skill_list = ""
        try:
            from app.skills.loader import compact_skill_list
            lines = compact_skill_list()
            if lines:
                sys_skill_list = ("\n\n## 可用技能（名称+一句话；需要细节时调用"
                                  " list_skills 工具）\n" + "\n".join(lines))
        except Exception:
            pass
        # ---------- A 检索优先生成（ash memory-first 移植） ----------
        from app.llm.retrieval import (memory_block, memory_need_judgment,
                                       retrieve_for_generation)
        need_mem, need_reason = memory_need_judgment(req.message, decision, snap, trail)
        mem_block = None
        if settings.retrieval_first_enabled and need_mem:
            hits = retrieve_for_generation(req.message, db)
            mem_block = memory_block(hits)
            decision["retrieval"] = {"needed": True, "reason": need_reason,
                                     "hits": len(hits)}
        else:
            decision["retrieval"] = {"needed": False, "reason": need_reason}
        # 上下文注入：记忆联想 / 认知网络 / 认知边界 / 目标（其他系统接入）
        ctx = decision.get("context") or {}
        extra_ctx = []
        if ctx.get("memory_top"):
            extra_ctx.append("[想起] " + "；".join(ctx["memory_top"][:2]))
        if ctx.get("graph_links"):
            extra_ctx.append("[关联] " + "；".join(ctx["graph_links"][:2]))
        if ctx.get("domain_confidence") == "unknown" and ctx.get("domain") != "general":
            extra_ctx.append(f"[边界] 对「{ctx['domain']}」把握不足——如实说不知道，不要编造")
        if ctx.get("goal_top"):
            extra_ctx.append("[目标] 正在推进：" + ctx["goal_top"])
        # pre_generate 钩子：内置 recent_context_inject（近期对话防重复注入）
        # 在此组装，可经 settings.pipeline_hooks_disabled 按名禁用
        pipeline.trigger("pre_generate",
                         {"extra_ctx": extra_ctx, "req": req,
                          "decision": decision, "snap": snap, "emo": emo})
        # 情绪调制：对方情绪强度≥60 时，输出层叠加感知与语气策略
        if emo["emotion"] and (emo["intensity"] or 0) >= 60:
            extra = (f"[当前感知] 对方情绪：{emo['emotion_cn']}"
                     f"（强度 {emo['intensity']:.0f}）。"
                     f"语气调整：{emo['modulation']['expression']}。")
            if emo.get("soothe"):
                extra += f"安抚方向：{emo['soothe']}。"
            extra_ctx.append(extra)
        # 生成参数包（R10 零静态输出：只注入数值，不注入任何例句）
        from app.llm.params import build_generation_params, params_to_prompt_block
        params = build_generation_params(snap, decision, emo)
        params_block = params_to_prompt_block(params)
        # 技能行动：注入技能步骤 + 脚本结果（她的真实行动力）
        skill_hints: list[str] = []
        if decision["action"] == "SKILL":
            body, output = engine.execute_skill(decision, req.message)
            skill_hint = (f"[行动选择] 你选择了使用技能「{decision.get('skill_name', '')}」。")
            if body:
                skill_hint += f"按以下步骤执行：\n{body[:4000]}"
            if output:
                skill_hint += f"\n\n技能脚本返回：\n{output[:1500]}"
            skill_hints.append(skill_hint)
        # 组装：人格核心(1.0) > 摘要(0.3) > 检索记忆(0.7) > 近期对话(0.9) > 参数包/约束
        from app.llm.context_builder import (build_weighted_context,
                                             recent_turn_block, summary_text)
        sys_prompt = build_weighted_context(
            persona_prompt=persona.system_prompt() + sys_skill_list,
            recent_turns=recent_turn_block(db),
            memory_block_text=mem_block,
            extra_ctx=extra_ctx,
            params_block=params_block,
            opening=opening,
            skill_hints=skill_hints,
            summary_text=summary_text(db),
        )
        gen_sys_prompt = sys_prompt
        messages = [
            {"role": "system", "content": sys_prompt},
            *req.history,
            {"role": "user", "content": req.message},
        ]
        # 工具调用（正规 skill）：技能声明的工具全部注册，模型在回复过程中真实调用
        from app.skills.loader import collect_tools, dispatch_tool
        tools = collect_tools()

        if tools:
            def _execute_sync(name, args):
                block = pipeline.trigger("pre_tool_use",
                                         {"tool": name, "args": args})
                if any(r for _, r in block):
                    reason = next(r for _, r in block if r)
                    return f"（工具被流水线拦截：{reason}）"
                result = dispatch_tool(name, args, db)
                pipeline.trigger("post_tool_use",
                                 {"tool": name, "args": args,
                                  "result": (result or "")[:200]})
                return result

            async def execute(name, args):
                loop = asyncio.get_running_loop()
                return await loop.run_in_executor(None, _execute_sync, name, args)

            async def call():
                return await client.chat_with_tools(
                    messages, tools, execute, temperature=temperature)
        else:
            async def call():
                return await client.chat(messages, temperature=temperature)

        try:
            reply = await degradation.guard(req.message, call)
            if not (reply or "").strip():
                log.warning("LLM 返回空回复，重试一次")
                reply = await call()
                if not (reply or "").strip():
                    raise DegradedError("L1b")
            set_setting("last_llm_success_at",
                        datetime.now(TZ).isoformat(timespec="seconds"), db)
        except DegradedError as de:
            if de.level == "L1b":
                reply = forest_generate(req.message, snap, db)["text"]
                decision["is_degraded"] = 1
            else:
                raise DegradedSilent()
        except LLMError as exc:
            # 恢复锁定期内失败只走 L1a（盲区一），这里保持原 503 语义
            log.warning("chat 失败（恢复锁定期）：%s", exc)
            raise
        # R15′ 认知闭合：回答成功 → 相关边 pred_error 消减（按边独立，验收 #12）
        from app.decisions.simulate import reduce_pred_error
        reduce_pred_error(decision["action"], db, topic=req.message)
        # 观点接力：正常回复后，自主决定是否接一句自己的观点
        if client.configured and not decision.get("is_degraded"):
            follow = engine.after_reply(req.message, req.session_id,
                                        emotion_intensity=emo["intensity"] or 0)
            if follow and follow.get("kind") == "followup":
                view = await _compose_view(follow["hook"])
                if view and not persona.selfcheck(view):
                    reply = reply + "\n\n" + view

    is_degraded = 1 if decision.get("is_degraded") else 0
    if not is_degraded:
        # R-1 后置链路已钩子化：cohesion → fidelity（人格保真）逐个执行，
        # 钩子可经 settings 禁用、逐次留痕（hook 事件）
        pg_ctx = {"reply": reply, "decision": decision, "trail": trail,
                  "req": req, "snap": snap, "gen_sys_prompt": gen_sys_prompt,
                  "temperature": temperature}
        await pipeline.trigger_async("post_generate", pg_ctx)
        reply = pg_ctx["reply"]
    store.log_conversation("assistant", reply, session_id=req.session_id,
                           is_degraded=is_degraded)
    # 记忆库修复：每轮写一条对话摘要进 episodic（recall/主动来源证明才有料）
    try:
        store.remember_turn(req.message, reply, topic=new_topic,
                            emotion=emo.get("emotion_cn"),
                            intensity=emo.get("intensity"),
                            is_degraded=is_degraded)
    except Exception:
        log.exception("情景记忆写入失败（不阻塞主链路）")
    # B 滚动摘要：每 N 轮压缩一次旧对话（best-effort，失败不阻塞主链路）
    if not is_degraded:
        try:
            from app.llm.context_builder import maybe_roll_summary
            await maybe_roll_summary(req.message, db, llm=client)
        except Exception:
            pass
    if is_degraded:
        log_event("degraded_reply", chars=len(reply or ""),
                  msg="降级回声已落库（is_degraded=1，不参与记忆召回）")
    else:
        issues = persona.selfcheck(reply)
        if issues:
            log.warning("回复自检发现问题：%s", issues)
    # RPE 回路（修复：DriveSystem.observe 从未被主链路调用）
    # 实际满足按规则估：连贯/称职/好奇/高效/被接受五个维度
    try:
        from app.decisions.drives import DriveSystem
        latency = _time.time() - _t0
        satisfaction = {
            "coherence": 0.8 if not (decision.get("cohesion_issues") or []) else 0.4,
            "competence": 0.3 if is_degraded else (
                0.5 if (decision.get("fidelity") or {}).get("regenerated") else 0.8),
            "curiosity": 0.8 if (decision.get("retrieval") or {}).get("hits") else 0.4,
            "efficiency": 0.8 if latency < 8 else 0.4,
            "social_approval": (0.8 if (emo.get("valence") or 0) > 0.2 else
                                0.3 if (emo.get("valence") or 0) < -0.2 else 0.5),
        }
        rpe = DriveSystem(db).observe_turn(decision.get("action") or "REPLY",
                                           satisfaction)
        decision["rpe"] = rpe
    except Exception:
        log.exception("RPE 记录失败（不阻塞主链路）")
    # 工作记忆 4 槽（修复：set_working 从未被主链路调用）
    try:
        store.refresh_working_context(
            topic=new_topic,
            goal=(decision.get("goal_top")
                  or (decision.get("context") or {}).get("goal_top")),
            mood=f"{emo.get('emotion_cn') or '平静'}"
                 f"（对方 {(emo.get('perceived') or {}).get('emotion_cn') or '—'}）",
            pending=((decision.get("pending_agenda") or [{}])[0].get("topic")
                     if decision.get("pending_agenda") else None))
    except Exception:
        log.exception("工作记忆刷新失败（不阻塞主链路）")
    # 完全详细日志：每轮聊天（成功/降级）都留全量真实数据
    from app.life.state import full_snapshot
    log_event(
        "chat_done",
        action=decision.get("action"),
        G=decision.get("G"),
        discourse_act=decision.get("discourse_act"),
        familiarity=decision.get("familiarity"),
        is_degraded=is_degraded,
        reply_chars=len(reply or ""),
        latency_ms=round((_time.time() - _t0) * 1000),
        input_chars=len(req.message),
        emotion=emo.get("emotion_cn"),
        emotion_intensity=emo.get("intensity"),
        cohesion_issues=decision.get("cohesion_issues") or [],
        snapshot=full_snapshot(db),
        msg=(f"chat 完成 | 回复 {len(reply or '')} 字 | "
             f"耗时 {round((_time.time() - _t0) * 1000)}ms | "
             f"action={decision.get('action')} G={decision.get('G')} "
             f"discourse={decision.get('discourse_act')} | is_degraded={is_degraded}"),
    )
    log.info("chat 完成 | 回复 %d 字 | is_degraded=%s",
             len(reply or ""), is_degraded)
    pipeline.trigger("stop",
                     {"decision": decision, "reply": reply,
                      "session_id": req.session_id})
    return reply, decision


@router.post("/chat", response_model=ChatResponse)
async def chat(req: ChatRequest):
    try:
        reply, decision = await _chat_core(req)
    except DegradedSilent:
        # L2 静默：纯状态码，无 message 字段（前端以 UI 占位符渲染）
        return ChatResponse(reply=None, model_id=client.model_id,
                            decision={}, status="degraded")
    except LLMError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return ChatResponse(reply=reply, model_id=client.model_id,
                        decision=_decision_public(decision))


async def _process_task(session_id: str, message: str, history: list) -> str:
    """异步任务处理器（走同一核心链路）。"""
    req = ChatRequest(message=message, history=history, session_id=session_id)
    try:
        reply, _ = await _chat_core(req)
        return reply or ""
    except DegradedSilent as exc:
        raise RuntimeError("degraded:L2") from exc
    except LLMError as exc:
        raise RuntimeError(str(exc)) from exc


# 绑定任务处理器（定义完成后回填）
tasks_service._process = _process_task


@router.post("/chat/async")
async def chat_async(req: ChatRequest):
    """异步聊天：立即返回 task_id，后台处理，轮询 /v1/tasks/{id} 取结果。"""
    try:
        task_id = tasks_service.submit(req.session_id, req.message, req.history)
    except asyncio.QueueFull:
        raise HTTPException(status_code=503, detail="任务队列已满，稍后再试")
    return {"task_id": task_id, "status": "pending"}


@router.get("/tasks/{task_id}")
def task_get(task_id: str):
    t = tasks_service.get(task_id)
    if t is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return t


@router.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    """WebSocket：流式聊天 + 接收主动消息推送。"""
    await ws_manager.connect(ws)
    try:
        while True:
            data = await ws.receive_json()
            kind = data.get("type")
            if kind == "ping":
                await ws.send_json({"type": "pong"})
            elif kind == "chat":
                message = str(data.get("message", ""))[:8000]
                session_id = str(data.get("session_id", "local"))
                try:
                    reply, decision = await _chat_core(ChatRequest(
                        message=message, session_id=session_id))
                    await ws.send_json({"type": "reply", "reply": reply,
                                        "decision": _decision_public(decision)})
                except DegradedSilent:
                    await ws.send_json({"type": "degraded",
                                        "status": "degraded", "is_degraded": 1})
                except Exception as exc:
                    await ws.send_json({"type": "error",
                                        "detail": str(exc)[:300]})
    except WebSocketDisconnect:
        ws_manager.disconnect(ws)


@router.get("/logs")
def logs_tail(lines: int = 100):
    """日志查询：返回 mind.log 最近 N 行（后台日志页同源）。"""
    f = LOG_DIR / "mind.log"
    if not f.is_file():
        return {"lines": []}
    content = f.read_text(encoding="utf-8", errors="replace").splitlines()
    return {"lines": content[-min(max(lines, 1), 2000):]}


@router.get("/persona")
async def persona_info():
    p = persona.persona
    return {
        "persona_id": p.persona_id,
        "identity_loaded": bool(p.identity),
        "voice_short_sentence_max_chars": p.voice.short_sentence_max_chars,
        "no_go_count": len(p.no_go),
        "model_tunings": list(p.tunings),
        "phrases_loaded": False,  # R10 零静态输出：phrases.md 已删除，保留字段兼容
    }


# ---------- 记忆 API（P3） ----------

class MemoryWrite(BaseModel):
    mtype: str = Field(..., pattern="^(episodic|semantic|emotional)$")
    content: str = Field(..., min_length=1)
    summary: str | None = None
    tags: list[str] = []
    importance: float = 0.5
    confidence: float = 0.5
    source: str | None = None
    emotion: str | None = None
    intensity: float | None = None


@router.post("/memory/write")
def memory_write(req: MemoryWrite):
    if req.mtype == "episodic":
        mem_id = store.add_episodic(req.content, req.summary, req.tags, req.importance)
    elif req.mtype == "semantic":
        mem_id = store.add_semantic(req.content, req.confidence, req.source)
    else:
        if req.emotion is None or req.intensity is None:
            raise HTTPException(400, "情绪记忆需要 emotion 与 intensity")
        mem_id = store.add_emotional(req.content, req.emotion, req.intensity)
    return {"id": mem_id, "mtype": req.mtype}


@router.get("/memory/search")
def memory_search(q: str, k: int = 5):
    k = min(max(k, 1), 20)
    return {"results": recall(q, k)}


@router.get("/memory/index")
def memory_index():
    rows = db.conn().execute(
        "SELECT topic, ref, promote_count FROM memory_index ORDER BY promote_count DESC"
    ).fetchall()
    return {"index": [dict(r) for r in rows]}


@router.post("/memory/compact")
def memory_compact():
    return weekly_compaction()


@router.get("/memory/stats")
def memory_stats():
    conn = db.conn()
    counts = {}
    for table in ("conversations", "episodic_memories", "semantic_memories",
                  "emotional_memories", "working_memory", "memory_index"):
        counts[table] = conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]
    return {"tables": counts, "db_path": str(DB_PATH)}


# ---------- 决策 API（P4） ----------

class DecisionRequest(BaseModel):
    message: str = Field(..., min_length=1)
    session_id: str = "local"


class OutcomeRequest(BaseModel):
    action: str
    outcome: str = Field(..., pattern="^(accepted|rejected)$")


class GoalRequest(BaseModel):
    content: str = Field(..., min_length=1)
    priority: int = 3
    progress: float = 0.0


@router.post("/decision")
def decision_run(req: DecisionRequest):
    """跑完整自主决策（L0-L2），返回决策记录。"""
    return engine.decide(req.message, req.session_id)


@router.get("/decision/log")
def decision_log_recent(k: int = 20):
    rows = db.conn().execute(
        "SELECT * FROM decision_log ORDER BY id DESC LIMIT ?", (min(max(k, 1), 100),)
    ).fetchall()
    return {"decisions": [dict(r) for r in rows]}


@router.post("/decision/outcome")
def decision_outcome(req: OutcomeRequest):
    """回合结果回写（学习闭环：动作统计影响下次 est_risk/澄清率）。"""
    record_outcome(req.action, req.outcome, db)
    return {"ok": True, "action": req.action, "outcome": req.outcome}


@router.post("/goals")
def goal_add(req: GoalRequest):
    cur = db.conn().execute(
        "INSERT INTO goals (content, priority, progress, last_progress_at)"
        " VALUES (?,?,?,?)",
        (req.content, req.priority, req.progress,
         datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")),
    )
    db.conn().commit()
    return {"id": cur.lastrowid}


@router.get("/goals")
def goal_list():
    rows = db.conn().execute(
        "SELECT * FROM goals WHERE status='active' ORDER BY priority DESC, id DESC"
    ).fetchall()
    return {"goals": [dict(r) for r in rows]}


class GoalProgressRequest(BaseModel):
    progress: float = Field(..., ge=0.0, le=1.0)


@router.post("/goals/{goal_id}/progress")
def goal_progress(goal_id: int, req: GoalProgressRequest):
    """S-3：推进目标 → 更新进度并重置空转计时。"""
    cur = db.conn().execute(
        "UPDATE goals SET progress=?, last_progress_at=? WHERE id=? AND status='active'",
        (req.progress,
         datetime.now(TZ).isoformat(timespec="seconds"), goal_id))
    db.conn().commit()
    if cur.rowcount == 0:
        raise HTTPException(404, "目标不存在或已关闭")
    return {"ok": True, "goal_id": goal_id, "progress": req.progress}


@router.get("/goals/proposals")
def goal_proposals():
    """M-3：目标提案列表（hint/proposed/confirmed/dismissed）。"""
    from app.goals.extract import proposals
    return {"proposals": proposals(db)}


@router.post("/goals/proposals/{proposal_id}/confirm")
def goal_proposal_confirm(proposal_id: int):
    """M-3：确认提案 → 正式落 goals 表。"""
    from app.goals.extract import confirm
    r = confirm(proposal_id, db)
    if not r.get("ok"):
        raise HTTPException(404, r.get("error"))
    return r


@router.post("/goals/proposals/{proposal_id}/dismiss")
def goal_proposal_dismiss(proposal_id: int):
    """M-3：搁置提案。"""
    from app.goals.extract import dismiss
    r = dismiss(proposal_id, db)
    if not r.get("ok"):
        raise HTTPException(404, r.get("error"))
    return r


class CronRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=200)
    delay_minutes: float = Field(..., gt=0, le=60 * 24 * 7)


@router.post("/cron")
def cron_schedule(req: CronRequest):
    """S-2：登记定时提醒（N 分钟后在对话里自然响起）。"""
    from app.service.cron import schedule
    r = schedule("remind", req.text, req.delay_minutes, db)
    if not r.get("ok"):
        raise HTTPException(400, r.get("error"))
    return r


@router.get("/cron")
def cron_list():
    """S-2：定时任务列表。"""
    from app.service.cron import list_scheduled
    return {"scheduled": list_scheduled(db)}


# ---------- 主动对话 API（P5） ----------

class ReviewRequest(BaseModel):
    shadow_id: int
    verdict: str = Field(..., pattern="^(like|annoy)$")


class FeedbackRequest(BaseModel):
    trigger_type: str
    response: str = Field(..., pattern="^(positive|neutral|negative|ignored)$")


class ProactiveSettingsReq(BaseModel):
    proactive_enabled: bool | None = None
    shadow_mode: bool | None = None
    proactive_daily_budget: int | None = None
    quiet_hours_start: str | None = None
    quiet_hours_end: str | None = None


@router.post("/proactive/trigger")
async def proactive_trigger(request: Request):
    """手动触发一次心跳（走完整 9 步决策链）。"""
    return await request.app.state.scheduler.run_once()


@router.get("/proactive/shadow")
def proactive_shadow(k: int = 20):
    rows = db.conn().execute(
        "SELECT * FROM shadow_log ORDER BY id DESC LIMIT ?", (min(max(k, 1), 100),)
    ).fetchall()
    return {"shadow": [dict(r) for r in rows]}


@router.get("/proactive/sent")
def proactive_sent(k: int = 20):
    rows = db.conn().execute(
        "SELECT * FROM proactive_sent ORDER BY id DESC LIMIT ?", (min(max(k, 1), 100),)
    ).fetchall()
    return {"sent": [dict(r) for r in rows]}


@router.post("/proactive/review")
def proactive_review(req: ReviewRequest):
    db.conn().execute(
        "UPDATE shadow_log SET review=? WHERE id=?", (req.verdict, req.shadow_id)
    )
    db.conn().commit()
    return {"ok": True, "shadow_id": req.shadow_id, "verdict": req.verdict}


@router.post("/proactive/feedback")
def proactive_feedback(req: FeedbackRequest):
    return apply_feedback(req.trigger_type, req.response, db)


@router.get("/proactive/settings")
def proactive_settings_get():
    keys = ("proactive_enabled", "shadow_mode", "proactive_daily_budget",
            "quiet_hours_start", "quiet_hours_end", "heartbeat_interval_seconds")
    return {k: get_setting(k, db) for k in keys}


@router.post("/proactive/settings")
def proactive_settings_post(req: ProactiveSettingsReq):
    budget = req.proactive_daily_budget
    if budget is not None:
        budget = max(1, min(200, budget))   # 写入口钳制（防 200000 级手滑）
    mapping = {
        "proactive_enabled": req.proactive_enabled,
        "shadow_mode": req.shadow_mode,
        "proactive_daily_budget": budget,
        "quiet_hours_start": req.quiet_hours_start,
        "quiet_hours_end": req.quiet_hours_end,
    }
    for k, v in mapping.items():
        if v is not None:
            set_setting(k, str(v).lower() if isinstance(v, bool) else str(v), db)
    return proactive_settings_get()


# ---------- 认知网络 / 边界 / 学习 API（P6） ----------

class BoundaryFeedbackReq(BaseModel):
    domain: str = Field(..., min_length=1)
    outcome: str = Field(..., pattern="^(correct|incorrect)$")
    correct_version: str | None = None


class LearnRunReq(BaseModel):
    topic: str = Field(..., min_length=1)


class ReviewReq(BaseModel):
    name: str = Field(..., min_length=1)


@router.get("/graph/stats")
def graph_stats_route():
    return graph_stats(db)


@router.get("/graph/neighbors")
def graph_neighbors(name: str, depth: int = 2):
    return neighbors(name, min(max(depth, 1), 3), db)


@router.get("/boundaries")
def boundaries_list():
    return {"boundaries": list_all(db)}


@router.post("/boundaries/check")
def boundaries_check(req: DecisionRequest):
    return boundary_check(req.message, db)


@router.post("/boundaries/feedback")
def boundaries_feedback(req: BoundaryFeedbackReq):
    if req.outcome == "correct":
        answered_correctly(req.domain, db)
    else:
        corrected(req.domain, req.correct_version or "", db)
    return {"ok": True, "domain": req.domain}


@router.get("/learn/queue")
def learn_queue_list():
    rows = db.conn().execute(
        "SELECT * FROM learn_queue ORDER BY id DESC LIMIT 50").fetchall()
    return {"queue": [dict(r) for r in rows]}


@router.post("/learn/discover")
def learn_discover():
    return {"discovered": discover(db)}


@router.post("/learn/run")
async def learn_run(req: LearnRunReq):
    """跑七步学习闭环（双源交叉验证 + 入图 + 审计）。"""
    return await run_learning(req.topic, db, llm=client)


@router.get("/learn/review")
def learn_review_due():
    return {"due": review_due(database=db)}


@router.post("/learn/review")
def learn_review_mark(req: ReviewReq):
    mark_reviewed(req.name, db)
    return {"ok": True, "name": req.name}


@router.get("/audit")
def audit_recent(k: int = 30):
    rows = db.conn().execute(
        "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (min(max(k, 1), 200),)
    ).fetchall()
    return {"audit": [dict(r) for r in rows]}


# ---------- 情绪与内部时钟 API（P7） ----------

class PerceiveReq(BaseModel):
    message: str = Field(..., min_length=1)


class DecayReq(BaseModel):
    rounds: int = 1


@router.get("/emotion")
def emotion_state():
    """双轨状态：perceived（她感知到的对方情绪，只观察）+ self（她自己的情绪）。"""
    s = emotion.state()
    row = db.conn().execute(
        "SELECT emotion, intensity FROM conversations WHERE role='user'"
        " AND emotion IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
    return {"state": s, "modulation": emotion.modulation(),
            "perceived": {"valence": s.get("user_perceived_valence"),
                          "arousal": s.get("user_perceived_arousal"),
                          "emotion": row["emotion"] if row else None,
                          "intensity": row["intensity"] if row else None},
            "self": {"valence": s.get("valence"), "arousal": s.get("arousal"),
                     "dominant": s.get("dominant")}}


@router.post("/emotion/perceive")
def emotion_perceive(req: PerceiveReq):
    return emotion.perceive(req.message)


@router.post("/emotion/decay")
def emotion_decay(req: DecayReq):
    return emotion.decay(max(1, min(req.rounds, 50)))


@router.get("/clock")
def clock_route():
    return clock_summary(db)


@router.get("/health/report")
def health_report():
    """参数健康度体检报告（随时可查；life loop 每天自动跑一次）。"""
    from app.life.health import daily_health_check
    return daily_health_check(db)


# ---------- 信念锚点 API（P9，防漂移核心） ----------

class BeliefProposeReq(BaseModel):
    content: str = Field(..., min_length=1)
    reason: str = ""


@router.get("/beliefs")
def beliefs_list():
    return {"beliefs": list_beliefs(database=db)}


@router.post("/beliefs/propose")
def beliefs_propose(req: BeliefProposeReq):
    """提案：进入 proposed 状态，**不生效**，等用户确认。"""
    return belief_propose(req.content, req.reason, db)


@router.post("/beliefs/{belief_id}/confirm")
def beliefs_confirm(belief_id: int):
    return belief_confirm(belief_id, db)


@router.post("/beliefs/{belief_id}/rollback")
def beliefs_rollback(belief_id: int):
    return belief_rollback(belief_id, db)


# ---------- 人格经验提案 API（E · ash 人格更新移植） ----------

@router.get("/persona/proposals")
def persona_proposals_list():
    from app.identity.persona_proposals import list_proposals
    return {"proposals": list_proposals(db)}


@router.post("/persona/proposals/{pid}/confirm")
def persona_proposal_confirm(pid: int):
    from app.identity.persona_proposals import confirm
    return confirm(pid, db, persona_layer=persona)


@router.post("/persona/proposals/{pid}/reject")
def persona_proposal_reject(pid: int):
    from app.identity.persona_proposals import reject
    return reject(pid, db)


@router.post("/persona/proposals/{pid}/rollback")
def persona_proposal_rollback(pid: int):
    from app.identity.persona_proposals import rollback
    return rollback(pid, db, persona_layer=persona)


# ---------- 技能 API ----------

@router.get("/skills")
def skills_list():
    from app.skills.loader import list_skills as _ls
    return {"skills": [{k: s.get(k) for k in
                        ("name", "dir", "description", "triggers", "has_script")}
                       for s in _ls()]}


@router.get("/skills/{name}")
def skills_get(name: str):
    from app.skills.loader import get_skill as _gs
    s = _gs(name)
    if not s:
        raise HTTPException(status_code=404, detail="技能不存在")
    return {k: s.get(k) for k in
            ("name", "dir", "description", "triggers", "body", "has_script")}


@router.post("/skills/reload")
def skills_reload():
    from app.skills.loader import list_skills as _ls
    return {"skills": len(_ls(reload=True))}


class SkillInstallReq(BaseModel):
    source_path: str = Field(..., min_length=1)
    triggers: list[str] = []
    force: bool = False


@router.post("/skills/install")
def skills_install(req: SkillInstallReq):
    """安装 Claude Code 格式技能（SKILL.md + 可选脚本）到她的技能库。"""
    from app.skills.installer import install_skill, parse_claude_skill
    try:
        parsed = parse_claude_skill(req.source_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    result = install_skill(req.source_path, triggers=req.triggers,
                           force=req.force, database=db)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error"))
    result["parsed"] = {"name": parsed["name"], "allowed_tools": parsed["allowed_tools"],
                        "no_model": parsed["no_model"]}
    return result


@router.post("/skills/validate")
def skills_validate(req: SkillInstallReq):
    """只校验不安装：预览 CC 格式技能的转换结果。"""
    from app.skills.installer import parse_claude_skill
    try:
        return parse_claude_skill(req.source_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ---------- 常驻生命系统 API（R1/R16/R20′） ----------

@router.get("/health/deep")
def health_deep_route():
    """健康自检六指标 + 振荡检测（R20′，验收 #21）。"""
    from app.life.maintenance import health_deep
    return health_deep(db)


@router.get("/life/log")
def life_log_route(k: int = 50):
    """生命日志 + 能力调用计数（验收 #16 数据源）。"""
    from app.life.state import state_version
    rows = db.conn().execute(
        "SELECT * FROM life_log ORDER BY id DESC LIMIT ?",
        (min(max(k, 1), 500),)).fetchall()
    caps = db.conn().execute("SELECT * FROM capability_usage").fetchall()
    return {"life_log": [dict(r) for r in rows],
            "capability_usage": {c["capability"]: c["count"] for c in caps},
            "state_version": state_version(db)}


@router.get("/subjective")
def subjective_route():
    """主观系统快照（R2 接入前为空结构，接口先落地）。"""
    from app.life.state import state as cognitive_state
    return {"subjective": cognitive_state.snapshot()["subjective"]}


@router.post("/state/rollback")
def state_rollback_route():
    """手动回滚到最近检查点（R17）：回写 DB 状态行 + 单例重建。"""
    from app.life.state import rollback_to_last_checkpoint, state as cognitive_state
    ok = rollback_to_last_checkpoint(db)
    cognitive_state.update_from_db()
    return {"ok": ok}
