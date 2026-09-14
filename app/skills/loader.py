"""技能系统：data/skills/<name>/ 下每个技能一个文件夹。

结构：
- SKILL.md：前置 YAML（name/description/triggers/tools）+ 正文步骤（提示词驱动）
- skill.py（可选）：定义真正的工具函数，如 `def xxx(args, db=None) -> str`
  —— 这些函数会成为她可以**真实调用**的工具（function calling），不是说明书。

工具（正规 skill 的核心）：模型在回复过程中主动发起调用 → 执行 → 拿到真实结果。
"""
import importlib.util
from pathlib import Path

import yaml

from app.config import DATA_DIR

SKILLS_DIR = DATA_DIR / "skills"

_cache: dict = {}


def _parse_front_matter(text: str) -> tuple[dict, str]:
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        end = 1
        while end < len(lines) and lines[end].strip() != "---":
            end += 1
        fm = yaml.safe_load("\n".join(lines[1:end])) or {}
        body = "\n".join(lines[end + 1:]).strip()
        return fm, body
    return {}, text


def list_skills(reload: bool = False) -> list[dict]:
    global _cache
    if _cache and not reload:
        return list(_cache.values())
    _cache = {}
    if SKILLS_DIR.is_dir():
        for d in sorted(SKILLS_DIR.iterdir()):
            f = d / "SKILL.md"
            if not d.is_dir() or not f.is_file():
                continue
            fm, body = _parse_front_matter(f.read_text(encoding="utf-8"))
            script = d / "skill.py"
            _cache[d.name] = {
                "name": fm.get("name", d.name),
                "dir": d.name,
                "description": fm.get("description", ""),
                "triggers": [str(t) for t in (fm.get("triggers") or [])],
                "tools": list(fm.get("tools") or []),
                "body": body,
                "has_script": script.is_file(),
                "script_path": script if script.is_file() else None,
                "no_model": bool(fm.get("disable-model-invocation", False)),
            }
    return list(_cache.values())


def get_skill(name: str) -> dict | None:
    if not _cache:      # 兜底：缓存未热身（如单独调用工具）时先扫描
        list_skills()
    return _cache.get(name)


def match_skill(user_text: str) -> dict | None:
    """触发词匹配（Claude Code 语义）：no_model 技能不自动触发，只按名字显式调用。

    1. 触发词命中（no_model 技能跳过）
    2. 显式点名：「用<技能名>」或用户文本包含技能名（≥4 字名）
    """
    for s in list_skills():
        if s.get("no_model"):
            continue
        for t in s["triggers"]:
            if t and t in user_text:
                return s
    for s in list_skills():
        name = s["name"]
        if name and (f"用{name}" in user_text or f"用 {name}" in user_text
                     or (len(name) >= 4 and name in user_text)):
            return s
    return None


def run_skill(skill: dict, db, user_text: str) -> str | None:
    """执行技能脚本（同步）；无脚本或失败返回 None。"""
    if not skill or not skill.get("script_path"):
        return None
    try:
        spec = importlib.util.spec_from_file_location(
            f"skill_{skill['dir']}", skill["script_path"])
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if not hasattr(mod, "run"):
            return None
        return str(mod.run(db, user_text) or "").strip() or None
    except Exception:
        return None


# ---------- 工具（function calling） ----------

# R-3 渐进披露内置工具：名字直接可调（不挂靠技能目录），模型按需拉取详情
BUILTIN_TOOLS: dict[str, object] = {}


def _tool_list_skills(args: dict, database=None) -> str:
    """内置工具 list_skills：返回全部技能的名录（名称/一句话/触发词/有无工具）。"""
    rows = []
    for s in list_skills():
        trig = "、".join(s["triggers"][:4]) or "（无触发词，需点名）"
        tools = "有工具" if s["tools"] else "纯提示"
        rows.append(f"- 「{s['name']}」{s['description']}（触发：{trig}；{tools}）")
    if not rows:
        return "（当前没有已安装的技能）"
    return "\n".join(rows)


BUILTIN_TOOLS["list_skills"] = _tool_list_skills


def _tool_todo_write(args: dict, database=None) -> str:
    """内置工具 todo_write（M-1）：增/完/删/整板替换/查待办。"""
    from app.service.todos import TodoBoard
    board = TodoBoard(database)
    action = (args or {}).get("action", "list")
    if action == "add":
        r = board.add(args.get("content", ""))
        return "已记下待办。" if r.get("ok") else f"记待办失败：{r.get('error')}"
    if action == "complete":
        r = board.complete(args.get("content") or args.get("id") or "")
        return "已标记完成。" if r.get("ok") else r.get("error", "标记失败")
    if action == "delete":
        r = board.delete(args.get("id") or args.get("content") or "")
        return "已删除。" if r.get("ok") else r.get("error", "删除失败")
    if action == "replace":
        items = args.get("items") or []
        if not isinstance(items, list):
            return "replace 需要 items 列表"
        r = board.replace(items)
        return f"待办板已更新为 {r.get('count')} 条。"
    return board.board_text()


BUILTIN_TOOLS["todo_write"] = _tool_todo_write


def _tool_task_update(args: dict, database=None) -> str:
    """内置工具 task_update（M-4）：长线任务状态流。"""
    from app.service.taskflow import TaskFlow
    flow = TaskFlow(database)
    status = (args or {}).get("status", "")
    if status == "list":
        return flow.status_text()
    r = flow.update(args.get("task", ""), status, args.get("note"))
    if not r.get("ok"):
        return f"任务状态更新失败：{r.get('error')}"
    return f"任务「{r['task']}」状态 → {r['status']}"


BUILTIN_TOOLS["task_update"] = _tool_task_update


def _tool_subagent(args: dict, database=None) -> str:
    """内置工具 subagent（S-1）：隔离上下文跑一个子代理，只取最终结论。"""
    agent = (args or {}).get("agent") or "general"
    prompt = (args or {}).get("prompt") or ""
    if not prompt.strip():
        return "（子代理需要 prompt）"
    try:
        max_rounds = int((args or {}).get("max_rounds") or 3)
    except (TypeError, ValueError):
        max_rounds = 3
    from app.agents.subagents import run_subagent_sync
    out = run_subagent_sync(agent, prompt, max_rounds=max_rounds)
    return out or "（子代理没有产出）"


BUILTIN_TOOLS["subagent"] = _tool_subagent


def _tool_remind(args: dict, database=None) -> str:
    """内置工具 remind（S-2）：登记定时提醒，到点会在对话里自然响起。"""
    from app.service.cron import schedule
    text = (args or {}).get("text", "")
    delay = (args or {}).get("delay_minutes",
                             (args or {}).get("minutes", 5))
    r = schedule("remind", text, delay, database)
    if not r.get("ok"):
        return f"（登记提醒失败：{r.get('error')}）"
    return f"已登记：{delay} 分钟后提醒「{text[:40]}」"


BUILTIN_TOOLS["remind"] = _tool_remind


def compact_skill_list() -> list[str]:
    """R-3 渐进披露：系统提示只注入「名称+一句话」，详情由 list_skills 工具按需取。"""
    out = []
    for s in list_skills():
        desc = (s["description"] or "").strip()
        if len(desc) > 42:
            desc = desc[:42] + "…"
        out.append(f"- 「{s['name']}」{desc}")
    return out


def collect_tools() -> list[dict]:
    """汇总所有技能声明的工具 + 内置工具为 OpenAI 函数格式。

    工具全名 = <技能目录>__<工具名>；内置工具直接用名字（如 list_skills）。
    """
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
    out.append({
        "type": "function",
        "function": {
            "name": "list_skills",
            "description": "列出她拥有的全部技能：名称、一句话说明、触发词、是否带可执行工具。"
                          "当你需要确认自己会什么、或找适合当前话题的技能时调用。",
            "parameters": {"type": "object", "properties": {}},
        },
    })
    out.append({
        "type": "function",
        "function": {
            "name": "todo_write",
            "description": "读写她自己的待办板（跨轮持久）。action 取值："
                          "list（查看）/add（content）/complete（content 或 id）/delete（id）/replace（items 列表整板替换）。"
                          "接下了要长期做的事就写进去，做完了就标记。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string",
                               "enum": ["list", "add", "complete", "delete", "replace"]},
                    "content": {"type": "string"},
                    "id": {"type": "integer"},
                    "items": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    })
    out.append({
        "type": "function",
        "function": {
            "name": "task_update",
            "description": "长线任务的状态机：started / in_progress / completed / failed，"
                          "或 list 查看进行中的任务。跨轮接力时先看这里再动手。",
            "parameters": {
                "type": "object",
                "properties": {
                    "task": {"type": "string", "description": "任务名"},
                    "status": {"type": "string",
                               "enum": ["started", "in_progress", "completed",
                                        "failed", "list"]},
                    "note": {"type": "string", "description": "进度备注（可选）"},
                },
                "required": ["task", "status"],
            },
        },
    })
    out.append({
        "type": "function",
        "function": {
            "name": "subagent",
            "description": "派一个隔离上下文的子代理去做小任务（研究/整理/规划），"
                          "只返回最终结论。agent 取值：general / learning / memory_scan / planner。",
            "parameters": {
                "type": "object",
                "properties": {
                    "agent": {"type": "string",
                              "enum": ["general", "learning", "memory_scan", "planner"]},
                    "prompt": {"type": "string", "description": "交给子代理的任务描述"},
                    "max_rounds": {"type": "integer", "description": "最大轮数，默认 3"},
                },
                "required": ["agent", "prompt"],
            },
        },
    })
    out.append({
        "type": "function",
        "function": {
            "name": "remind",
            "description": "登记一个定时提醒（到点会在对话里自然响起）。"
                          "对方说「N 分钟后提醒我」时用它。",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "要提醒的内容"},
                    "delay_minutes": {"type": "number",
                                      "description": "多少分钟后提醒"},
                },
                "required": ["text", "delay_minutes"],
            },
        },
    })
    return out


def _module_for(dir_name: str):
    skill = get_skill(dir_name)
    if not skill or not skill.get("script_path"):
        return None
    spec = importlib.util.spec_from_file_location(
        f"skill_{dir_name}", skill["script_path"])
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def dispatch_tool(full_name: str, args: dict, database=None) -> str | None:
    """按全名执行工具：<技能目录>__<函数名>(args)。执行失败返回错误文本。

    内置工具（如 list_skills）直接用名字。R-2：执行前过权限三闸
    （硬拒绝/规则/确认），被拒返回拒绝原因并审计。database 可注入（测试隔离）。
    """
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
            return f"（工具被权限闸拦截：{reason}）"
    try:
        mod = _module_for(dir_name)
        if mod is None or not hasattr(mod, fn_name):
            return f"（技能 {dir_name} 没有工具 {fn_name}）"
        fn = getattr(mod, fn_name)
        if not callable(fn):
            return f"（工具 {fn_name} 不可调用）"
        out = fn(args)
        return str(out or "").strip() or "（工具没有返回结果）"
    except Exception as exc:
        return f"（工具执行失败：{exc}）"
