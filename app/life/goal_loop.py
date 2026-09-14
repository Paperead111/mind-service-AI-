# -*- coding: utf-8 -*-
"""S-3 · 目标循环：24h 空转检测 → 把事实摆回她眼前。

- 每个 tick 检查 active 且 progress<1 的目标，last_progress_at 距现在超过
  max_tolerable_idle_hours（默认 24h）→ 记 goal_loop 事件 + 写入待浮现提醒
- 提醒由 pre_generate 钩子 alert_surface 注入下一轮对话上下文（她不被打断，
  只在有对话时自然浮现）
- 不替她做决定：目标推进与否始终是她的选择
"""
import json
from datetime import datetime, timedelta, timezone

from app.config import settings
from app.db import Database, db
from app.logging_setup import log_event


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _now_dt() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def idle_goals(database: Database | None = None) -> list[dict]:
    """超过容忍空转时长的进行中目标。"""
    rows = (database or db).conn().execute(
        "SELECT * FROM goals WHERE status='active' AND progress < 1").fetchall()
    out = []
    for r in rows:
        lp = r["last_progress_at"]
        try:
            last = (datetime.fromisoformat(lp)
                    if lp else datetime(1970, 1, 1, tzinfo=timezone.utc))
        except ValueError:
            last = datetime(1970, 1, 1, tzinfo=timezone.utc)
        idle_h = (_now_dt() - last).total_seconds() / 3600.0
        tol = float(r["max_tolerable_idle_hours"] or 24.0)
        if idle_h > tol:
            out.append({**dict(r), "idle_hours": round(idle_h, 1)})
    return out


def goal_loop_tick(elapsed_seconds: float, database: Database | None = None,
                   llm=None) -> dict:
    """tick 钩子：空转目标 → 事件 + 待浮现提醒。"""
    dbx = database or db
    if not settings.goal_loop_enabled:
        return {"checked": 0, "idle": 0, "skipped": "disabled"}
    idle = idle_goals(dbx)
    if not idle:
        return {"checked": 0, "idle": 0}
    from app.proactive.settings import set_setting
    alerts = [{"content": g["content"][:40], "idle_hours": g["idle_hours"]}
              for g in idle[:3]]
    for g in idle:
        log_event("goal_loop", goal=g["content"][:40],
                  idle_hours=g["idle_hours"],
                  msg=f"目标空转 {g['idle_hours']}h：{g['content'][:40]}")
    set_setting("goal_idle_alert", json.dumps(alerts, ensure_ascii=False), dbx)
    return {"checked": len(idle), "idle": len(idle)}
