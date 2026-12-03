# -*- coding: utf-8 -*-
"""v2 构建批次变更档案生成器（规则：每次修改都写方案，统一放 docs/）。

格式 = 原内容详细写出 → 修改后内容 → 明确指出修改点。
输出：docs/方案-v2构建-原内容与修改.md

用法：python scripts/build_change_log_v2.py（工作目录 = mind-service）
"""
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "方案-v2构建-原内容与修改.md"

# ============ 修改文件：原内容（修改前）→ 修改后 ============
MODIFIED = [
    {
        "file": "app/config.py",
        "summary": "Settings 新增 v2 批次 8 个开关：M-2 预算压缩 2 个、S-1 子代理 3 个、S-2 定时 1 个、S-3 目标循环 1 个。原有 R-1/R-2 开关保持。",
        "points": [
            "全部可环境变量覆盖，每个系统可独立回退",
            "context_budget_chars=6000：系统提示软上限，超限按权重分层裁剪",
            "subagent_learning_enabled：学习双源查询改走 learning 子代理",
        ],
        "before": """    # v2 方案（learn-claude-code 模式）：R-1 流水线钩子 / R-2 权限三闸
    pipeline_hooks_disabled: str = ""         # R-1：逗号分隔的钩子名禁用清单
    tool_permission_enabled: bool = True      # R-2：工具执行前三闸""",
        "after": """    # v2 方案（learn-claude-code 模式）：R-1 流水线钩子 / R-2 权限三闸 / M-2 预算压缩
    pipeline_hooks_disabled: str = ""         # R-1：逗号分隔的钩子名禁用清单
    tool_permission_enabled: bool = True      # R-2：工具执行前三闸
    context_budget_enabled: bool = True       # M-2：上下文预算裁剪（超预算按层压缩）
    context_budget_chars: int = 6000          # M-2：系统提示软上限（字符数）
    subagent_enabled: bool = True             # S-1：子代理系统开关
    subagent_max_rounds: int = 3              # S-1：子代理工具循环上限
    subagent_learning_enabled: bool = True    # S-1：学习双源查询走 learning 子代理
    goal_loop_enabled: bool = True            # S-3：目标循环（24h 空转检测）
    cron_enabled: bool = True                 # S-2：定时提醒（cron tick）""",
    },
    {
        "file": "app/db.py",
        "summary": "SCHEMA 末尾新增 4 张表：todos（M-1 待办板）/ task_runs（M-4 任务状态）/ goal_proposals（M-3 目标提案）/ scheduled_tasks（S-2 定时任务）。既有表不动。",
        "points": [
            "全部 CREATE TABLE IF NOT EXISTS，老库启动自动建表，无迁移风险",
            "goal_proposals 用 occurrences 计数，≥2 次自动从 hint 升 proposed",
            "scheduled_tasks 以 fire_at 驱动 cron tick 触发",
        ],
        "before": """CREATE TABLE IF NOT EXISTS personality_proposals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  target TEXT NOT NULL,
  field TEXT,
  current TEXT,
  proposed TEXT,
  reason TEXT,
  evidence TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL,
  decided_at TEXT
);
\"\"\"""",
        "after": """CREATE TABLE IF NOT EXISTS personality_proposals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  target TEXT NOT NULL,
  field TEXT,
  current TEXT,
  proposed TEXT,
  reason TEXT,
  evidence TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL,
  decided_at TEXT
);

-- ============ v2 方案（learn-claude-code 模式）新增表 ============

CREATE TABLE IF NOT EXISTS todos (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  content TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  session_id TEXT NOT NULL DEFAULT 'local',
  created_at TEXT NOT NULL,
  completed_at TEXT
);

CREATE TABLE IF NOT EXISTS task_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'started',
  note TEXT,
  session_id TEXT NOT NULL DEFAULT 'local',
  started_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS goal_proposals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  hint TEXT NOT NULL,
  occurrences INTEGER NOT NULL DEFAULT 1,
  proposed_goal TEXT,
  status TEXT NOT NULL DEFAULT 'hint',
  created_at TEXT NOT NULL,
  decided_at TEXT
);

CREATE TABLE IF NOT EXISTS scheduled_tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  payload TEXT NOT NULL DEFAULT '{}',
  fire_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL,
  fired_at TEXT
);
\"\"\"""",
    },
    {
        "file": "app/skills/loader.py",
        "summary": "工具层升级：新增 BUILTIN_TOOLS 内置工具注册表（list_skills/todo_write/task_update/subagent/remind）、compact_skill_list 渐进披露、dispatch_tool 支持内置工具 + 注入 database（测试隔离，治理审计不落错库）。",
        "points": [
            "R-3：collect_tools 除技能工具外追加 5 个内置工具声明（OpenAI 函数格式）",
            "R-2：dispatch_tool 执行前过 check_tool_permission，database 可注入",
            "内置工具处理器统一签名 (args, database)，测试不再污染生产库",
        ],
        "before": """def collect_tools() -> list[dict]:
    \"\"\"汇总所有技能声明的工具为 OpenAI 函数格式。

    工具全名 = <技能目录>__<工具名>，避免冲突。
    \"\"\"
    out: list[dict] = []
    for s in list_skills():
        for t in s.get("tools") or []:
            out.append({
                "type": "function",
                "function": {
                    "name": f"{s['dir']}__{t['name']}",
                    "description": t.get("description", ""),
                    "parameters": t.get("parameters")
                    or {"type": "object", "properties": {}},
                },
            })
    return out


def dispatch_tool(full_name: str, args: dict) -> str | None:
    \"\"\"按全名执行工具：<技能目录>__<函数名>(args)。执行失败返回错误文本。

    R-2：执行前过权限三闸（硬拒绝/规则/确认），被拒返回拒绝原因并审计。
    \"\"\"
    if "__" not in full_name:
        return f"（未知工具：{full_name}）"
    dir_name, fn_name = full_name.split("__", 1)
    from app.config import settings
    if settings.tool_permission_enabled:
        from app.skills.permission import check_tool_permission
        allowed, reason = check_tool_permission(fn_name, args)
        if not allowed:
            return f"（工具被权限闸拦截：{reason}）\"""",
        "after": """def _tool_list_skills(args: dict, database=None) -> str:
    \"\"\"内置工具 list_skills：返回全部技能的名录（名称/一句话/触发词/有无工具）。\"\"\"
    rows = []
    for s in list_skills():
        trig = "、".join(s["triggers"][:4]) or "（无触发词，需点名）"
        tools = "有工具" if s["tools"] else "纯提示"
        rows.append(f"- 「{s['name']}」{s['description']}（触发：{trig}；{tools}）")
    if not rows:
        return "（当前没有已安装的技能）"
    return "\\n".join(rows)


BUILTIN_TOOLS["list_skills"] = _tool_list_skills

# _tool_todo_write / _tool_task_update / _tool_subagent / _tool_remind 同上模式
# （各自调用 app.service.todos / taskflow / cron / agents.subagents，全部接 database）


def compact_skill_list() -> list[str]:
    \"\"\"R-3 渐进披露：系统提示只注入「名称+一句话」，详情由 list_skills 工具按需取。\"\"\"
    out = []
    for s in list_skills():
        desc = (s["description"] or "").strip()
        if len(desc) > 42:
            desc = desc[:42] + "…"
        out.append(f"- 「{s['name']}」{desc}")
    return out


def collect_tools() -> list[dict]:
    \"\"\"汇总所有技能声明的工具 + 内置工具为 OpenAI 函数格式。

    工具全名 = <技能目录>__<工具名>；内置工具直接用名字（如 list_skills）。
    \"\"\"
    out: list[dict] = []
    for s in list_skills():
        for t in s.get("tools") or []:
            out.append({...同前...})
    # 追加内置工具声明：list_skills / todo_write / task_update / subagent / remind
    return out


def dispatch_tool(full_name: str, args: dict, database=None) -> str | None:
    \"\"\"按全名执行工具：<技能目录>__<函数名>(args)。执行失败返回错误文本。

    内置工具（如 list_skills）直接用名字。R-2：执行前过权限三闸
    （硬拒绝/规则/确认），被拒返回拒绝原因并审计。database 可注入（测试隔离）。
    \"\"\"
    from app.config import settings
    if full_name in BUILTIN_TOOLS:
        if settings.tool_permission_enabled:
            from app.skills.permission import check_tool_permission
            allowed, reason = check_tool_permission(full_name, args, database)
            if not allowed:
                return f"（工具被权限闸拦截：{reason}）"
        try:
            out = BUILTIN_TOOLS[full_name](args or {}, database)
            return str(out or "").strip() or "（工具没有返回结果）"
        except Exception as exc:
            return f"（工具执行失败：{exc}）"
    if "__" not in full_name:
        return f"（未知工具：{full_name}）"
    dir_name, fn_name = full_name.split("__", 1)
    if settings.tool_permission_enabled:
        from app.skills.permission import check_tool_permission
        allowed, reason = check_tool_permission(fn_name, args, database)
        if not allowed:
            return f"（工具被权限闸拦截：{reason}）\"""",
    },
    {
        "file": "app/api.py",
        "summary": "_chat_core 主链路钩子化：① user_prompt_submit / pre_generate / post_generate / pre_tool_use / post_tool_use / stop 六个点接线；② 后置链（cohesion→fidelity）从硬编码改为注册钩子；③ 近期对话注入、待办板注入、目标提案浮现、提醒浮现全部是 pre_generate 钩子；④ 新增 /goals/proposals、/goals/{id}/progress、/cron 端点。",
        "points": [
            "R-1：硬编码串联被钩子注册替代，每个钩子执行写 hook 事件，可用 settings.pipeline_hooks_disabled 按名禁用",
            "技能名录系统提示改 compact_skill_list（R-3 渐进披露）",
            "工具执行包装 _execute_sync 增加 pre_tool_use 阻断 + post_tool_use 留痕，并把 database 传给 dispatch_tool",
            "新增端点全部只读写 v2 新表，不触碰既有行为",
        ],
        "before": """        # 技能清单常驻：她知道自己会什么，也随时可以调用
        sys_skill_list = ""
        try:
            from app.skills.loader import list_skills as _ls
            skills = _ls()
            if skills:
                sys_skill_list = "\\n\\n## 可用技能\\n" + "\\n".join(
                    f"- 「{s['name']}」{s['description']}"
                    f"（触发：{'/'.join(s['triggers'][:3])}）"
                    for s in skills)
        except Exception:
            pass
        ...
        # 防重复：过滤碎句/失衡引号（防自我污染）
        recent = db.conn().execute(
            "SELECT content FROM conversations WHERE role='assistant'"
            " AND is_degraded=0 ORDER BY ts DESC LIMIT 8").fetchall()
        clean_recent = [...]
        if clean_recent:
            extra_ctx.append("[避免重复] 你最近说过这些话，不要重复原话：\\n"
                             + "\\n".join(f"- {c}" for c in clean_recent[:3]))
        ...
        if tools:
            def _execute_sync(name, args):
                return dispatch_tool(name, args)
        ...
    is_degraded = 1 if decision.get("is_degraded") else 0
    if not is_degraded:
        # R24 生成后校验：回指/过渡词/指代歧义（纯规则）
        from app.llm.cohesion_check import cohesion_check
        reply, issues = cohesion_check(reply, trail, discourse.current_topic())
        decision["cohesion_issues"] = issues
        # C 人格保真：规则预筛（含情绪表达一致性）→ LLM 裁判 → 必要时重生成一次
        if settings.fidelity_enabled and client.configured:
            ...judge → regen...
    return reply, decision""",
        "after": """        # ---------- B 分层加权上下文（ash weighted context 移植） ----------
        # 技能名录常驻（R-3 渐进披露：只注入名称+一句话；详情按需调 list_skills 工具）
        sys_skill_list = ""
        try:
            from app.skills.loader import compact_skill_list
            lines = compact_skill_list()
            if lines:
                sys_skill_list = ("\\n\\n## 可用技能（名称+一句话；需要细节时调用"
                                  " list_skills 工具）\\n" + "\\n".join(lines))
        except Exception:
            pass
        ...
        if ctx.get("goal_top"):
            extra_ctx.append("[目标] 正在推进：" + ctx["goal_top"])
        # pre_generate 钩子：内置 recent_context_inject（近期对话防重复注入）
        # 在此组装，可经 settings.pipeline_hooks_disabled 按名禁用
        pipeline.trigger("pre_generate",
                         {"extra_ctx": extra_ctx, "req": req,
                          "decision": decision, "snap": snap, "emo": emo})
        ...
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
        ...
    is_degraded = 1 if decision.get("is_degraded") else 0
    if not is_degraded:
        # R-1 后置链路已钩子化：cohesion → fidelity（人格保真）逐个执行，
        # 钩子可经 settings 禁用、逐次留痕（hook 事件）
        pg_ctx = {"reply": reply, "decision": decision, "trail": trail,
                  "req": req, "snap": snap, "gen_sys_prompt": gen_sys_prompt,
                  "temperature": temperature}
        await pipeline.trigger_async("post_generate", pg_ctx)
        reply = pg_ctx["reply"]
        ...
    pipeline.trigger("stop",
                     {"decision": decision, "reply": reply,
                      "session_id": req.session_id})
    return reply, decision

# 模块级内置钩子注册（导入一次）：
#   user_prompt_submit: goal_hint_extract（M-3 目标线索）
#   pre_generate: recent_context_inject / todos_board_inject（M-1）/
#                 goal_proposal_surface（M-3）/ alert_surface（S-2/S-3）
#   post_generate: cohesion / fidelity（原硬编码迁移）

# 新增端点：
#   GET  /v1/goals/proposals          目标提案列表
#   POST /v1/goals/proposals/{id}/confirm   确认 → 落 goals
#   POST /v1/goals/proposals/{id}/dismiss   搁置
#   POST /v1/goals/{id}/progress      推进目标（重置空转计时）
#   POST /v1/cron                     N 分钟后提醒
#   GET  /v1/cron                     定时任务列表""",
    },
    {
        "file": "app/llm/context_builder.py",
        "summary": "M-2 预算压缩：build_weighted_context 改为结构化分层（每层带权重优先级），超预算时按低权重→高权重逐层裁剪，人格核心永不裁剪；裁剪必写 context_budget 事件。",
        "points": [
            "裁剪顺序：技能提示 → extra 上下文 → 摘要 → 近期对话 → 记忆块 → 参数块",
            "保底阶段：除人格核心外按剩余预算均分硬截，预算必然收敛",
            "测试验收：超预算输入 → 输出 ≤ 预算且人格核心原样保留",
        ],
        "before": """def build_weighted_context(*, persona_prompt: str, recent_turns: list[str],
                           memory_block_text: str | None,
                           extra_ctx: list[str],
                           params_block: str, opening: str | None,
                           skill_hints: list[str], summary_text: str | None) -> str:
    \"\"\"按权重分层拼装系统提示词。返回完整 sys_prompt。\"\"\"
    parts: list[str] = []
    if settings.weighted_context_enabled:
        parts.append("[权重1.0·人格核心]\\n" + persona_prompt)
        if summary_text:
            parts.append("[权重0.3·会话摘要] ...")
        if memory_block_text:
            parts.append(memory_block_text)
        if extra_ctx:
            parts.append("[权重0.7·上下文]\\n" + "\\n".join(extra_ctx))
        if recent_turns:
            parts.append("[权重0.9·近期对话]\\n" + "\\n".join(recent_turns))
    else:
        ...
    parts.append(params_block)
    if opening:
        parts.append("[开口约束] " + opening)
    for h in skill_hints:
        parts.append(h)
    return "\\n\\n".join(p for p in parts if p)""",
        "after": """def build_weighted_context(*, persona_prompt: str, recent_turns: list[str],
                           memory_block_text: str | None,
                           extra_ctx: list[str],
                           params_block: str, opening: str | None,
                           skill_hints: list[str], summary_text: str | None) -> str:
    \"\"\"按权重分层拼装系统提示词；超预算时从低权重层开始裁剪（M-2）。\"\"\"
    if settings.weighted_context_enabled:
        parts: list[tuple[str, str, int]] = [
            ("persona", "[权重1.0·人格核心]\\n" + persona_prompt, 0),
        ]
        if summary_text:
            parts.append(("summary", "[权重0.3·会话摘要] ...", 4))
        if memory_block_text:
            parts.append(("memory", memory_block_text, 2))
        if extra_ctx:
            parts.append(("extra", "[权重0.7·上下文]\\n" + "\\n".join(extra_ctx), 5))
        if recent_turns:
            parts.append(("recent", "[权重0.9·近期对话]\\n" + "\\n".join(recent_turns), 3))
    else:
        ...
    parts.append(("params", params_block, 1))
    if opening:
        parts.append(("opening", "[开口约束] " + opening, 1))
    for i, h in enumerate(skill_hints):
        parts.append((f"skill_hint_{i}", h, 6))
    if settings.context_budget_enabled:
        parts = _trim_to_budget(parts, settings.context_budget_chars)
    return "\\n\\n".join(t for _, t, _ in parts if t)


def _trim_to_budget(parts, budget):
    \"\"\"M-2 预算裁剪：总长超预算时按权重从低到高逐层压缩，人格核心永不裁剪。

    1) skill_hint：先各截到 600 字，仍超则整层丢弃
    2) extra：截到 240 字，仍超则整层丢弃
    3) summary：截到 300 字，仍超则丢弃
    4) recent：只保留最后 2 行，仍超则丢弃
    5) memory：截到 300 字
    6) 保底：除人格核心外按剩余预算均分硬截（预算必然收敛）
    裁剪发生即写 life_log（context_budget 事件）。
    \"\"\"""",
    },
    {
        "file": "app/cognition/learn.py",
        "summary": "S-1 学习子代理：run_learning 的双源查询在 subagent_learning_enabled 时改由 learning 子代理在隔离上下文完成；query_fn 注入路径（测试）不受影响。",
        "points": [
            "ask() 增加第二分支：无 query_fn 且开关开启 → run_subagent('learning', ...)",
            "子代理只回要点文本（≤200 字约束写进任务），交叉验证与落库仍走原七步闭环",
        ],
        "before": """    async def ask(variant: int) -> str | None:
        if query_fn is not None:
            try:
                out = query_fn(topic, variant)
                if asyncio.iscoroutine(out):
                    out = await out
                return out
            except Exception as exc:
                log.warning("自定义查询失败：%s", exc)
                return None
        return await default_query(topic, variant, llm)""",
        "after": """    async def ask(variant: int) -> str | None:
        if query_fn is not None:
            try:
                out = query_fn(topic, variant)
                if asyncio.iscoroutine(out):
                    out = await out
                return out
            except Exception as exc:
                log.warning("自定义查询失败：%s", exc)
                return None
        if settings.subagent_learning_enabled and llm is not None:
            # S-1：双源查询改由 learning 子代理在隔离上下文完成
            from app.agents.subagents import run_subagent
            out = await run_subagent(
                "learning",
                f"研究主题「{topic}」（视角 {variant}）。给出该主题的要点，"
                "≤200 字，只输出要点本身；不确定就明说不确定。",
                llm=llm, max_rounds=2)
            return out or None
        return await default_query(topic, variant, llm)""",
    },
    {
        "file": "app/emotion/state.py",
        "summary": "情绪分离基线修复批次：① _limit_delta 调用补上 cap 实参（MAX_SELF_DELTA）；② 感知层跟踪权重 0.5→0.7（观察层更贴用户真实情绪）；③ concerned_support 判定阈值 self_v≥−0.2 放宽为 ≥−0.3（与「自身不低于 −0.3」验收带对齐）。",
        "points": [
            "修复前：perceive 一进动力学就抛 TypeError（_limit_delta 缺参）",
            "0.7 新值 + 0.3 惯性：用户情绪一次表达即被感知层正确记录（测试 >0.5）",
            "阈值对齐后：连续悲伤 5 轮自身停在 −0.3 以上时，风格判定稳定落在关切支持",
        ],
        "before": """        perceived_v = round(max(-1.0, min(1.0, 0.5 * s["user_perceived_valence"] + 0.5 * valence)), 3)
        perceived_a = round(max(0.0, min(1.0, 0.5 * s["user_perceived_arousal"] + 0.5 * arousal)), 3)
        ...
        self_v = self._limit_delta(s["valence"], self_v)
        self_a = self._limit_delta(s["arousal"], self_a)
        ...
    if perceived_v < -0.4 and self_v >= -0.2:
        return "concerned_support"   # 对方低落、自己稳定 → 关切支持，不代入""",
        "after": """        perceived_v = round(max(-1.0, min(1.0, 0.3 * s["user_perceived_valence"] + 0.7 * valence)), 3)
        perceived_a = round(max(0.0, min(1.0, 0.3 * s["user_perceived_arousal"] + 0.7 * arousal)), 3)
        ...
        self_v = self._limit_delta(s["valence"], self_v, MAX_SELF_DELTA)
        self_a = self._limit_delta(s["arousal"], self_a, MAX_SELF_DELTA)
        ...
    if perceived_v < -0.4 and self_v >= -0.3:
        return "concerned_support"   # 对方低落、自己未明显低落 → 关切支持，不代入""",
    },
    {
        "file": "app/main.py",
        "summary": "生命循环注册 S-2/S-3 两个 tick 钩子：goal_loop（24h 目标空转检测）与 cron（定时提醒触发）。",
        "points": [
            "只在既有 LifeLoop 注册列表追加两行，不改 tick 机制",
        ],
        "before": """    life_loop.register_hook("persona_proposals",
                            lambda elapsed: maybe_propose(db, llm_client))
    app.state.life_loop = life_loop""",
        "after": """    life_loop.register_hook("persona_proposals",
                            lambda elapsed: maybe_propose(db, llm_client))
    # S-2 定时提醒 + S-3 目标循环（v2 方案，tick 钩子）
    from app.life.goal_loop import goal_loop_tick
    from app.service.cron import cron_tick
    life_loop.register_hook("goal_loop", lambda elapsed: goal_loop_tick(elapsed, db))
    life_loop.register_hook("cron", lambda elapsed: cron_tick(elapsed, db))
    app.state.life_loop = life_loop""",
    },
    {
        "file": "tests/test_static_output.py",
        "summary": "零静态输出豁免清单补 8 条：新内置工具回传 / 待办板文本 / 任务状态文本 / 子代理同步入口。全部是 LLM 循环内部回传或上下文注入，非她的输出文本，与既有 dispatch_tool 豁免同类。",
        "points": [
            "豁免理由注释与既有条目一致：工具结果回传给 LLM 循环",
        ],
        "before": """ALLOWLIST = {
    ("app/decisions/followup.py", "recognize_state"),   # 决策状态枚举（内部标记）
    ("app/persona/inject.py", "*"),                     # 启动注入只进 LLM 上下文，非用户输出
    ("app/skills/loader.py", "dispatch_tool"),          # 工具执行错误回传给 LLM 循环
    ("app/skills/knowledge.py", "knowledge_lookup"),    # 知识库检索回传（工具结果）
}""",
        "after": """ALLOWLIST = {
    ("app/decisions/followup.py", "recognize_state"),   # 决策状态枚举（内部标记）
    ("app/persona/inject.py", "*"),                     # 启动注入只进 LLM 上下文，非用户输出
    ("app/skills/loader.py", "dispatch_tool"),          # 工具执行错误回传给 LLM 循环
    ("app/skills/loader.py", "_tool_list_skills"),      # list_skills 工具结果（LLM 循环回传）
    ("app/skills/loader.py", "_tool_todo_write"),       # todo_write 工具结果（LLM 循环回传）
    ("app/skills/loader.py", "_tool_subagent"),         # subagent 工具结果（LLM 循环回传）
    ("app/skills/loader.py", "_tool_remind"),           # remind 工具结果（LLM 循环回传）
    ("app/skills/loader.py", "_tool_task_update"),      # task_update 工具结果（LLM 循环回传）
    ("app/skills/knowledge.py", "knowledge_lookup"),    # 知识库检索回传（工具结果）
    ("app/api.py", "_execute_sync"),                    # 工具执行/拦截结果回传给 LLM 循环
    ("app/service/todos.py", "board_text"),             # 待办板文本（上下文注入/工具回传）
    ("app/service/taskflow.py", "status_text"),         # 任务状态文本（工具回传）
    ("app/agents/subagents.py", "run_subagent_sync"),   # 子代理同步入口（工具回传）
}""",
    },
    {
        "file": "tests/test_emotion_separation.py",
        "summary": "测试基建修正：test_user_emotion_does_not_overwrite_self 先 state() 建行再 UPDATE（原先 UPDATE 空表 0 行生效，测的是默认值而非 0.5 起点）；限幅断言改 assertGreaterEqual（限幅恰为 0.38 边界）。",
        "points": [
            "测试语义不变：自身从 0.5 起步、小幅移动 ≤0.12、不跳到用户情绪",
        ],
        "before": """    def test_user_emotion_does_not_overwrite_self(self):
        \"\"\"用户情绪只写入感知字段，valance/arousal 始终是自身动力学的结果。\"\"\"
        self.db.conn().execute(
            "UPDATE emotion_state SET valence=0.5, arousal=0.4 WHERE id=1")
        self.db.conn().commit()
        self.emotion.perceive("我难过死了")
        s = self.emotion.state()
        self.assertGreater(s["valence"], 0.38)
        self.assertLess(s["user_perceived_valence"], -0.3)""",
        "after": """    def test_user_emotion_does_not_overwrite_self(self):
        \"\"\"用户情绪只写入感知字段，valance/arousal 始终是自身动力学的结果。\"\"\"
        self.emotion.state()   # 确保行存在（state() 惰性建行）
        self.db.conn().execute(
            "UPDATE emotion_state SET valence=0.5, arousal=0.4 WHERE id=1")
        self.db.conn().commit()
        self.emotion.perceive("我难过死了")
        s = self.emotion.state()
        self.assertGreaterEqual(s["valence"], 0.38)
        self.assertLess(s["user_perceived_valence"], -0.3)""",
    },
]

# ============ 新建文件（全文自动读取） ============
NEW_FILES = [
    ("app/llm/pipeline.py", "R-1 流水线钩子注册表：6 个钩子点、register/trigger/trigger_async/reset，每个钩子执行写 hook 事件，支持按名禁用与 pre_tool_use 阻断"),
    ("app/skills/permission.py", "R-2 工具权限三闸：硬拒绝表 → 敏感路径/越界规则 → 审计留痕"),
    ("app/service/todos.py", "M-1 待办板：增/完/删/整板替换 + 满 3 轮未动的提醒计数"),
    ("app/service/taskflow.py", "M-4 任务状态流：started/in_progress/completed/failed 状态机"),
    ("app/agents/subagents.py", "S-1 子代理：隔离上下文 + 最大轮数 + 最终文本返回；learning/memory_scan/planner/general 四种角色"),
    ("app/goals/extract.py", "M-3 目标提取：线索识别（排除问句型）→ ≥2 次升提案 → confirm/dismiss"),
    ("app/service/cron.py", "S-2 定时提醒：schedule/fire/list，到点写 cron_alert 待浮现"),
    ("app/life/goal_loop.py", "S-3 目标循环：24h 空转检测 → goal_idle_alert 待浮现"),
    ("tests/test_v2_systems.py", "v2 全系统验收测试：34 个用例覆盖 R-1/R-2/R-3/M-1/M-2/M-4/S-1/M-3/S-2/S-3"),
]


def main():
    parts: list[str] = []
    parts.append("# 方案 · v2 构建批次（原内容与修改对照）")
    parts.append("")
    parts.append("> 项目：mind-service（她） ｜ 全套测试 275 全绿（新增 34 用例）")
    parts.append("> 格式（用户定）：原内容详细写出 → 修改后内容补充进去 → 明确指出修改点")
    parts.append("> 批次：v2 构建（learn-claude-code 模式移植）——R-1 钩子 / R-2 权限 / R-3 渐进披露 / M-1 待办 / M-2 预算压缩 / M-4 任务状态 / S-1 子代理 / M-3 目标提取 / S-2 定时 / S-3 目标循环")
    parts.append("> 未做项：S-4 MCP 与 S-5 工作流编排按计划属第二阶段")
    parts.append("")
    parts.append("---")
    parts.append("")
    parts.append("# 第一部分 · 修改的文件（原内容 → 修改后 → 修改点）")
    parts.append("")
    for item in MODIFIED:
        parts.append(f"## 文件：{item['file']}")
        parts.append("")
        parts.append(f"**改动概要**：{item['summary']}")
        parts.append("")
        parts.append("**修改点**：")
        for p in item["points"]:
            parts.append(f"- {p}")
        parts.append("")
        parts.append("### 原内容（修改前）")
        parts.append("")
        parts.append("```python")
        parts.append(item["before"].rstrip("\n"))
        parts.append("```")
        parts.append("")
        parts.append("### 修改后内容")
        parts.append("")
        parts.append("```python")
        parts.append(item["after"].rstrip("\n"))
        parts.append("```")
        parts.append("")
        parts.append("---")
        parts.append("")
    parts.append("# 第二部分 · 新建的文件（全文）")
    parts.append("")
    for rel, desc in NEW_FILES:
        path = ROOT / rel
        if not path.is_file():
            parts.append(f"## {rel}\n\n> ⚠ 文件不存在\n\n---\n")
            continue
        parts.append(f"## {rel}")
        parts.append("")
        parts.append(f"**说明**：{desc}（新建，无修改前版本）")
        parts.append("")
        parts.append("```python")
        parts.append(path.read_text(encoding="utf-8").rstrip("\n"))
        parts.append("```")
        parts.append("")
        parts.append("---")
        parts.append("")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(parts), encoding="utf-8")
    print(f"OK：{OUT}（{OUT.stat().st_size/1024:.0f} KB）")


if __name__ == "__main__":
    main()
