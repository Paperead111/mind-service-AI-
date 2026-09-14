# -*- coding: utf-8 -*-
"""M-1 · 待办板（TodoWrite 移植）：她的长期任务清单，跨轮持久。

- todo_write 内置工具读写此板（add/complete/delete/replace/list）
- 生成前钩子 todos_board_inject：有未完成项时注入轻量清单；
  距上次待办活动满 3 轮用户消息时附提醒（Claude Code 的 todo 提醒计数）
- 全部写 life_log（todo 事件）——「待办系统在转」可对账
"""
from datetime import datetime, timezone

from app.db import Database, db
from app.logging_setup import log_event

REMIND_AFTER_TURNS = 3          # 距上次待办活动满 N 轮用户消息 → 提醒
BOARD_INJECT_MAX = 5            # 系统提示最多注入几条未完成项


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class TodoBoard:
    def __init__(self, database: Database | None = None):
        self.db = database or db

    def list(self) -> list[dict]:
        rows = self.db.conn().execute(
            "SELECT * FROM todos WHERE session_id='local'"
            " ORDER BY status='pending' DESC, id").fetchall()
        return [dict(r) for r in rows]

    def pending(self) -> list[dict]:
        return [t for t in self.list() if t["status"] == "pending"]

    def add(self, content: str) -> dict:
        content = (content or "").strip()
        if not content:
            return {"ok": False, "error": "内容为空"}
        cur = self.db.conn().execute(
            "INSERT INTO todos (content, status, session_id, created_at)"
            " VALUES (?, 'pending', 'local', ?)", (content[:200], _now()))
        self.db.conn().commit()
        self.touch()
        log_event("todo", action="add", content=content[:80],
                  msg=f"待办新增：{content[:80]}")
        return {"ok": True, "id": cur.lastrowid}

    def complete(self, key: str) -> dict:
        conn = self.db.conn()
        row = self._find(key)
        if row is None:
            return {"ok": False, "error": f"没有这条待办：{key}"}
        conn.execute("UPDATE todos SET status='completed', completed_at=?"
                     " WHERE id=?", (_now(), row["id"]))
        conn.commit()
        self.touch()
        log_event("todo", action="complete", content=row["content"][:80],
                  msg=f"待办完成：{row['content'][:80]}")
        return {"ok": True, "id": row["id"]}

    def delete(self, key: str) -> dict:
        conn = self.db.conn()
        row = self._find(key)
        if row is None:
            return {"ok": False, "error": f"没有这条待办：{key}"}
        conn.execute("DELETE FROM todos WHERE id=?", (row["id"],))
        conn.commit()
        self.touch()
        log_event("todo", action="delete", content=row["content"][:80],
                  msg=f"待办删除：{row['content'][:80]}")
        return {"ok": True, "id": row["id"]}

    def replace(self, items: list) -> dict:
        """整板替换（Claude Code 语义）：先清空再写入新清单。"""
        conn = self.db.conn()
        conn.execute("DELETE FROM todos WHERE session_id='local'")
        for it in items or []:
            text = str(it.get("content", it) if isinstance(it, dict)
                      else it).strip()[:200]
            if text:
                conn.execute(
                    "INSERT INTO todos (content, status, session_id, created_at)"
                    " VALUES (?, ?, 'local', ?)",
                    (text, it.get("status", "pending") if isinstance(it, dict)
                     else "pending", _now()))
        conn.commit()
        self.touch()
        log_event("todo", action="replace", count=len(items or []),
                  msg=f"待办整板替换：{len(items or [])} 条")
        return {"ok": True, "count": len(items or [])}

    def board_text(self) -> str:
        """清单文本（工具回传 / 上下文注入共用）。"""
        todos = self.list()
        if not todos:
            return "（待办板为空）"
        lines = []
        for i, t in enumerate(todos, 1):
            mark = "✓" if t["status"] == "completed" else "□"
            lines.append(f"{mark} {i}. {t['content']}")
        return "\n".join(lines)

    # ---------- 提醒计数 ----------

    def _find(self, key: str):
        key = (key or "").strip()
        try:
            return self.db.conn().execute(
                "SELECT * FROM todos WHERE id=?", (int(key),)).fetchone()
        except ValueError:
            rows = self.db.conn().execute(
                "SELECT * FROM todos WHERE content LIKE ? LIMIT 1",
                (f"%{key}%",)).fetchall()
            return rows[0] if rows else None

    def touch(self) -> None:
        """记录最近一次待办活动（写入 system_settings 时间戳）。"""
        from app.proactive.settings import set_setting
        set_setting("todos_last_activity_at", _now(), self.db)

    def turns_since_activity(self) -> int:
        from app.proactive.settings import get_setting
        since = get_setting("todos_last_activity_at", self.db) or ""
        rows = self.db.conn().execute(
            "SELECT COUNT(*) c FROM conversations WHERE role='user' AND ts > ?",
            (since,)).fetchall()
        return rows[0]["c"] if rows else 0

    def reminder_if_due(self) -> str | None:
        """满 3 轮未动待办且有未完成项 → 返回提醒文本；否则 None。"""
        pending = self.pending()
        if not pending:
            return None
        turns = self.turns_since_activity()
        if turns < REMIND_AFTER_TURNS:
            return None
        items = "；".join(t["content"][:24] for t in pending[:3])
        more = f"等 {len(pending)} 件" if len(pending) > 3 else f"共 {len(pending)} 件"
        return (f"你还有未完成的待办（{more}）：{items}。"
                "如果和现在的话题无关，不要硬提；继续做之前说好的事。")
