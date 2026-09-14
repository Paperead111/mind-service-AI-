# -*- coding: utf-8 -*-
"""M-4 · 任务状态流（结构化任务状态移植）：长线工作显式状态机。

task_update 内置工具：started → in_progress → completed / failed，
每次迁移写 task_runs 表 + life_log（task_state 事件）。
状态不是写给自己看的仪式，而是给后续轮次/子代理的接力信息。
"""
from datetime import datetime, timezone

from app.db import Database, db
from app.logging_setup import log_event

STATUSES = ("started", "in_progress", "completed", "failed")


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class TaskFlow:
    def __init__(self, database: Database | None = None):
        self.db = database or db

    def update(self, task: str, status: str, note: str | None = None) -> dict:
        task = (task or "").strip()[:100]
        if not task:
            return {"ok": False, "error": "任务名不能为空"}
        if status not in STATUSES:
            return {"ok": False, "error": f"未知状态：{status}（{STATUSES}）"}
        conn = self.db.conn()
        latest = conn.execute(
            "SELECT id FROM task_runs WHERE task=? AND session_id='local'"
            " ORDER BY id DESC LIMIT 1", (task,)).fetchone()
        if latest is not None and status != "started":
            conn.execute(
                "UPDATE task_runs SET status=?, note=?, updated_at=? WHERE id=?",
                (status, (note or "")[:300], _now(), latest["id"]))
        else:
            conn.execute(
                "INSERT INTO task_runs (task, status, note, session_id,"
                " started_at, updated_at) VALUES (?,?,?,'local',?,?)",
                (task, status, (note or "")[:300], _now(), _now()))
        conn.commit()
        log_event("task_state", task=task, status=status,
                  msg=f"任务状态：{task} → {status}")
        return {"ok": True, "task": task, "status": status}

    def current(self) -> list[dict]:
        rows = self.db.conn().execute(
            "SELECT task, status, note, updated_at FROM task_runs"
            " WHERE session_id='local' AND status IN"
            " ('started','in_progress') ORDER BY id DESC LIMIT 10").fetchall()
        return [dict(r) for r in rows]

    def status_text(self) -> str:
        rows = self.current()
        if not rows:
            return "（当前没有进行中的任务）"
        lines = [f"- [{r['status']}] {r['task']}"
                 + (f"：{r['note']}" if r["note"] else "") for r in rows]
        return "\n".join(lines)
