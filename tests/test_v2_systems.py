"""v2 方案（learn-claude-code 模式）系统验收测试。

覆盖：R-1 流水线钩子 / R-2 权限三闸 / R-3 渐进披露 / M-2 预算压缩 /
M-1 待办板+提醒 / M-4 任务状态流 / S-1 子代理 / M-3 目标提取 /
S-2 定时提醒 / S-3 目标循环。

运行：python -m pytest tests/test_v2_systems.py -q
"""
import asyncio
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.config import settings
from app.db import Database
from app.llm.pipeline import (HOOK_POINTS, _registry, register, reset,
                              trigger, trigger_async)

TEST_DB = Path(r"D:\DeepSeek Harness\mind-service\.tmp\test_v2.db")


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _ago(hours: float) -> str:
    return (datetime.now(timezone.utc).astimezone()
            - timedelta(hours=hours)).isoformat(timespec="seconds")


def _later(seconds: float) -> str:
    return (datetime.now(timezone.utc).astimezone()
            + timedelta(seconds=seconds)).isoformat(timespec="seconds")


class V2Case(unittest.TestCase):
    def setUp(self):
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(TEST_DB) + suffix)
            if p.exists():
                p.unlink()
        self.db = Database(TEST_DB)
        self._saved_registry = {p: list(v) for p, v in _registry.items()}

    def tearDown(self):
        _registry.clear()
        _registry.update({p: list(v) for p, v in
                          self._saved_registry.items()})
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(TEST_DB) + suffix)
            if p.exists():
                p.unlink()


# ================= R-1 流水线钩子 =================

class TestPipeline(V2Case):
    def test_register_and_trigger(self):
        reset()
        try:
            hits = []
            register("user_prompt_submit", "t_hook",
                     lambda ctx: hits.append(ctx["x"]))
            trigger("user_prompt_submit", {"x": 1})
            self.assertEqual(hits, [1])
        finally:
            reset()

    def test_unknown_point_rejected(self):
        with self.assertRaises(ValueError):
            register("no_such_point", "x", lambda ctx: None)

    def test_disabled_hook_skipped(self):
        reset()
        try:
            hits = []
            register("post_generate", "t_dis", lambda ctx: hits.append(1))
            old = settings.pipeline_hooks_disabled
            settings.pipeline_hooks_disabled = "t_dis"
            try:
                trigger("post_generate", {})
                self.assertEqual(hits, [])
            finally:
                settings.pipeline_hooks_disabled = old
        finally:
            reset()

    def test_trigger_async_awaits_coroutine(self):
        reset()
        try:
            async def coro(ctx):
                return ctx["x"] * 2
            register("post_generate", "t_async", coro)
            results = asyncio.run(trigger_async("post_generate", {"x": 21}))
            self.assertEqual(results, [("t_async", 42)])
        finally:
            reset()

    def test_pre_tool_use_block_stops(self):
        reset()
        try:
            later = []
            register("pre_tool_use", "gate", lambda ctx: "不允许")
            register("pre_tool_use", "after", lambda ctx: later.append(1))
            results = trigger("pre_tool_use", {"tool": "rm"})
            self.assertEqual(results, [("gate", "不允许")])
            self.assertEqual(later, [])   # 阻断后不再执行后续钩子
        finally:
            reset()

    def test_hook_points_registered(self):
        self.assertEqual(len(HOOK_POINTS), 6)


# ================= R-2 权限三闸 =================

class TestPermission(V2Case):
    def test_hard_deny_names(self):
        from app.skills.permission import check_tool_permission
        for name in ("delete", "rm", "exec", "shutil", "os.remove"):
            allowed, reason = check_tool_permission(name, {}, database=self.db)
            self.assertFalse(allowed, name)
            self.assertIn("硬拒绝", reason)

    def test_hard_deny_patterns(self):
        from app.skills.permission import check_tool_permission
        allowed, reason = check_tool_permission(
            "run_cmd", {"cmd": "rm -rf /tmp/x"}, database=self.db)
        self.assertFalse(allowed)
        self.assertIn("rm", reason)

    def test_sensitive_paths(self):
        from app.skills.permission import check_tool_permission
        for path in (".env", "mind.db", "persona", "app/db.py"):
            allowed, _ = check_tool_permission(
                "read_file", {"path": path}, database=self.db)
            self.assertFalse(allowed, path)

    def test_outside_workspace_absolute_path(self):
        from app.skills.permission import check_tool_permission
        allowed, reason = check_tool_permission(
            "read_file", {"path": r"C:\Windows\System32\x"}, database=self.db)
        self.assertFalse(allowed)
        self.assertIn("越界", reason)

    def test_normal_tool_allowed_and_audited(self):
        from app.skills.permission import check_tool_permission
        allowed, _ = check_tool_permission(
            "get_weather", {"city": "北京"}, database=self.db)
        self.assertTrue(allowed)
        row = self.db.conn().execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(row["action"], "tool_allow")


# ================= R-3 渐进披露 =================

class TestSkillsR3(V2Case):
    def test_collect_tools_contains_builtins(self):
        from app.skills.loader import collect_tools
        names = {t["function"]["name"] for t in collect_tools()}
        for b in ("list_skills", "todo_write", "task_update", "subagent",
                  "remind"):
            self.assertIn(b, names)

    def test_list_skills_tool(self):
        from app.skills.loader import dispatch_tool
        out = dispatch_tool("list_skills", {}, self.db)
        self.assertIsInstance(out, str)
        self.assertTrue(out.strip())

    def test_compact_list_shorter_than_full(self):
        from app.skills.loader import compact_skill_list, list_skills
        compact = compact_skill_list()
        full = list_skills()
        self.assertLessEqual(sum(len(x) for x in compact),
                             sum(len(f"{s['name']}{s['description']}"
                                     + "/".join(s["triggers"])) for s in full))


# ================= M-2 预算压缩 =================

class TestBudget(V2Case):
    def test_trim_to_budget_keeps_persona(self):
        from app.llm.context_builder import build_weighted_context
        persona = "核心人格提示词：" + "字" * 400
        old_budget = settings.context_budget_chars
        old_enabled = settings.context_budget_enabled
        settings.context_budget_chars = 800
        settings.context_budget_enabled = True
        try:
            out = build_weighted_context(
                persona_prompt=persona,
                recent_turns=["我：" + "x" * 500] * 6,
                memory_block_text="[权重0.7·记忆检索] " + "y" * 900,
                extra_ctx=["z" * 600, "w" * 600, "v" * 600],
                params_block="参数",
                opening=None,
                skill_hints=["h" * 1200],
                summary_text="s" * 800)
            self.assertLessEqual(len(out), 800)
            self.assertIn("核心人格提示词", out)   # W1.0 人格核心未被裁剪
        finally:
            settings.context_budget_chars = old_budget
            settings.context_budget_enabled = old_enabled

    def test_under_budget_untouched(self):
        from app.llm.context_builder import build_weighted_context
        old = settings.context_budget_chars
        settings.context_budget_chars = 100000
        try:
            out = build_weighted_context(
                persona_prompt="p", recent_turns=["a"], memory_block_text=None,
                extra_ctx=[], params_block="x", opening=None,
                skill_hints=[], summary_text=None)
            self.assertIn("p", out)
        finally:
            settings.context_budget_chars = old


# ================= M-1 待办板 =================

class TestTodos(V2Case):
    def test_board_lifecycle(self):
        from app.service.todos import TodoBoard
        board = TodoBoard(self.db)
        board.add("写周报")
        board.add("回邮件")
        self.assertEqual(len(board.pending()), 2)
        r = board.complete("周报")
        self.assertTrue(r["ok"])
        self.assertEqual(len(board.pending()), 1)
        board.delete("回邮件")
        self.assertEqual(len(board.pending()), 0)

    def test_replace_board(self):
        from app.service.todos import TodoBoard
        board = TodoBoard(self.db)
        board.replace([{"content": "A"}, {"content": "B"}])
        self.assertEqual(len(board.pending()), 2)
        board.replace([{"content": "C"}])
        self.assertEqual(len(board.pending()), 1)

    def test_reminder_after_three_turns(self):
        from app.service.todos import TodoBoard
        board = TodoBoard(self.db)
        board.add("准备材料")
        self.assertIsNone(board.reminder_if_due())
        conn = self.db.conn()
        for i in range(3):
            conn.execute(
                "INSERT INTO conversations (role, content, ts) VALUES"
                " ('user', ?, ?)", (f"消息{i}", _later(10 + i * 10)))
        conn.commit()
        reminder = board.reminder_if_due()
        self.assertIsNotNone(reminder)
        self.assertIn("未完成的待办", reminder)
        # 动过待办（touch）→ 计时归零
        conn.execute("DELETE FROM conversations WHERE role='user'")
        conn.commit()
        board.touch()
        self.assertEqual(board.turns_since_activity(), 0)
        self.assertIsNone(board.reminder_if_due())

    def test_todo_write_tool(self):
        from app.skills.loader import dispatch_tool
        out = dispatch_tool("todo_write", {"action": "add", "content": "测试待办"},
                            self.db)
        self.assertIn("已记下", out)
        out = dispatch_tool("todo_write", {"action": "list"}, self.db)
        self.assertIn("测试待办", out)


# ================= M-4 任务状态流 =================

class TestTaskFlow(V2Case):
    def test_state_transitions(self):
        from app.service.taskflow import TaskFlow
        flow = TaskFlow(self.db)
        self.assertTrue(flow.update("搬家计划", "started")["ok"])
        self.assertTrue(flow.update("搬家计划", "in_progress", "找房子")["ok"])
        self.assertTrue(flow.update("搬家计划", "completed")["ok"])
        rows = self.db.conn().execute(
            "SELECT * FROM task_runs WHERE task='搬家计划'").fetchall()
        self.assertEqual(len(rows), 1)      # 同一任务状态迁移在同一条记录上
        self.assertEqual(rows[0]["status"], "completed")

    def test_bad_status_rejected(self):
        from app.service.taskflow import TaskFlow
        flow = TaskFlow(self.db)
        r = flow.update("X", "flying")
        self.assertFalse(r["ok"])

    def test_task_update_tool(self):
        from app.skills.loader import dispatch_tool
        out = dispatch_tool("task_update",
                            {"task": "学吉他", "status": "started"}, self.db)
        self.assertIn("started", out)
        out = dispatch_tool("task_update", {"task": "", "status": "list"},
                            self.db)
        self.assertIn("学吉他", out)


# ================= S-1 子代理 =================

class FakeLLM:
    """无工具子代理用的假 LLM：async chat 返回固定文本。"""

    def __init__(self, text="子代理最终结论"):
        self.text = text
        self.calls = []

    async def chat(self, messages, temperature=None):
        self.calls.append(messages)
        return self.text


class TestSubagents(V2Case):
    def test_run_subagent_isolated_single_shot(self):
        from app.agents.subagents import run_subagent
        fake = FakeLLM("研究结论：xxx")
        out = asyncio.run(run_subagent(
            "learning", "研究主题A", fake, persona_prompt="人格提示"))
        self.assertEqual(out, "研究结论：xxx")
        self.assertEqual(len(fake.calls), 1)          # 无工具 = 单发
        self.assertIn("人格提示", fake.calls[0][0]["content"])

    def test_disabled_returns_empty(self):
        from app.agents.subagents import run_subagent
        old = settings.subagent_enabled
        settings.subagent_enabled = False
        try:
            out = asyncio.run(run_subagent("learning", "x", FakeLLM()))
            self.assertEqual(out, "")
        finally:
            settings.subagent_enabled = old

    def test_subagent_tool_needs_prompt(self):
        from app.skills.loader import dispatch_tool
        out = dispatch_tool("subagent", {"agent": "general", "prompt": ""},
                            self.db)
        self.assertIn("prompt", out)


# ================= M-3 目标提取 =================

class TestGoalExtract(V2Case):
    def test_extract_hint(self):
        from app.goals.extract import extract_hint
        self.assertEqual(extract_hint("我想学英语"), "英语")
        self.assertEqual(extract_hint("我打算下半年考研"), "下半年考研")
        self.assertIsNone(extract_hint("我想知道明天天气"))
        self.assertIsNone(extract_hint("今天吃啥"))

    def test_two_hints_propose_then_confirm(self):
        from app.goals.extract import (confirm, dismiss, pending_proposals,
                                       record_hint)
        r1 = record_hint("我想学英语", self.db)
        self.assertEqual(r1["status"], "hint")
        r2 = record_hint("我想学英语，认真的", self.db)
        self.assertEqual(r2["status"], "proposed")
        ps = pending_proposals(self.db)
        self.assertEqual(len(ps), 1)
        r = confirm(ps[0]["id"], self.db)
        self.assertTrue(r["ok"])
        goal = self.db.conn().execute(
            "SELECT * FROM goals WHERE id=?", (r["goal_id"],)).fetchone()
        self.assertEqual(goal["content"], "英语")

    def test_dismiss(self):
        from app.goals.extract import dismiss, proposals, record_hint
        for _ in range(2):
            record_hint("我想学吉他", self.db)
        ps = [p for p in proposals(self.db) if p["status"] == "proposed"]
        self.assertTrue(dismiss(ps[0]["id"], self.db)["ok"])


# ================= S-2 定时提醒 =================

class TestCron(V2Case):
    def test_schedule_and_fire(self):
        from app.proactive.settings import get_setting
        from app.service.cron import cron_tick, list_scheduled, schedule
        r = schedule("remind", "喝水", 0.1, self.db)
        self.assertTrue(r["ok"])
        self.assertEqual(list_scheduled(self.db)[0]["status"], "pending")
        # 把触发时间拨到过去，验证 tick 的触发逻辑（不依赖真实等待）
        self.db.conn().execute(
            "UPDATE scheduled_tasks SET fire_at=? WHERE id=?",
            (_ago(0.01), r["id"]))
        self.db.conn().commit()
        out = cron_tick(1.0, self.db)
        self.assertEqual(out["fired"], 1)
        self.assertEqual(list_scheduled(self.db)[0]["status"], "fired")
        alert = json.loads(get_setting("cron_alert", self.db))
        self.assertEqual(alert, ["喝水"])

    def test_bad_kind_rejected(self):
        from app.service.cron import schedule
        r = schedule("explode", "x", 5, self.db)
        self.assertFalse(r["ok"])

    def test_remind_tool(self):
        from app.skills.loader import dispatch_tool
        out = dispatch_tool("remind", {"text": "打电话", "delay_minutes": 5},
                            self.db)
        self.assertIn("已登记", out)


# ================= S-3 目标循环 =================

class TestGoalLoop(V2Case):
    def _add_goal(self, content, last_progress_at):
        self.db.conn().execute(
            "INSERT INTO goals (content, priority, progress,"
            " max_tolerable_idle_hours, last_progress_at, status)"
            " VALUES (?,3,0.0,24.0,?,'active')", (content, last_progress_at))
        self.db.conn().commit()

    def test_idle_goal_alert(self):
        from app.life.goal_loop import goal_loop_tick
        from app.proactive.settings import get_setting
        self._add_goal("练琴", _ago(30))
        out = goal_loop_tick(1.0, self.db)
        self.assertEqual(out["idle"], 1)
        alert = json.loads(get_setting("goal_idle_alert", self.db))
        self.assertEqual(alert[0]["content"], "练琴")

    def test_fresh_goal_no_alert(self):
        from app.life.goal_loop import goal_loop_tick
        from app.proactive.settings import get_setting
        self._add_goal("练琴", _now())
        out = goal_loop_tick(1.0, self.db)
        self.assertEqual(out["idle"], 0)
        self.assertIn(get_setting("goal_idle_alert", self.db), (None, "", "[]"))


if __name__ == "__main__":
    unittest.main()
