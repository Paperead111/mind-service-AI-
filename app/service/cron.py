# -*- coding: utf-8 -*-
"""S-2 · 定时提醒（cron 调度移植）：她答应过的「N 分钟后提醒」真的会响。

- schedule：scheduled_tasks 落一行（kind/payload/fire_at）
- cron_tick（life loop 钩子）：到点的 pending 任务 → fired + 写待浮现提醒
- 提醒由 pre_generate 钩子 alert_surface 注入下一轮对话上下文
- 全程 life_log（cron_scheduled / cron_fired 事件）
"""
import json
from datetime import datetime, timedelta, timezone

from app.config import settings
from app.db import Database, db
from app.logging_setup import log_event

KINDS = ("remind",)


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def schedule(kind: str, text: str, delay_minutes: float,
             database: Database | None = None) -> dict:
    """登记一个定时任务；返回 {ok, id, fire_at}。"""
    if kind not in KINDS:
        return {"ok": False, "error": f"未知任务类型：{kind}"}
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "提醒内容为空"}
    try:
        delay = float(delay_minutes)
    except (TypeError, ValueError):
        return {"ok": False, "error": "延迟分钟数无效"}
    delay = max(0.1, min(delay, 60 * 24 * 7))   # 0.1 分钟 ~ 7 天
    fire_at = (_now_dt() + timedelta(minutes=delay)).isoformat(timespec="seconds")
    cur = (database or db).conn().execute(
        "INSERT INTO scheduled_tasks (kind, payload, fire_at, status, created_at)"
        " VALUES (?,?,?,'pending',?)",
        (kind, json.dumps({"text": text[:200]}, ensure_ascii=False),
         fire_at, _now()))
    (database or db).conn().commit()
    log_event("cron_scheduled", kind=kind, id=cur.lastrowid, fire_at=fire_at,
              msg=f"定时提醒已登记：{delay:.1f} 分钟后（{text[:40]}）")
    return {"ok": True, "id": cur.lastrowid, "fire_at": fire_at}


def _now_dt() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def list_scheduled(database: Database | None = None) -> list[dict]:
    rows = (database or db).conn().execute(
        "SELECT * FROM scheduled_tasks ORDER BY"
        " status='pending' DESC, fire_at").fetchall()
    return [dict(r) for r in rows]


def cron_tick(elapsed_seconds: float, database: Database | None = None,
              llm=None) -> dict:
    """tick 钩子：触发所有到点 pending 任务。"""
    dbx = database or db
    if not settings.cron_enabled:
        return {"fired": 0, "skipped": "disabled"}
    now = _now()
    rows = dbx.conn().execute(
        "SELECT * FROM scheduled_tasks WHERE status='pending' AND fire_at <= ?",
        (now,)).fetchall()
    alerts = []
    for r in rows:
        try:
            payload = json.loads(r["payload"] or "{}")
        except json.JSONDecodeError:
            payload = {}
        text = str(payload.get("text", ""))[:200]
        dbx.conn().execute(
            "UPDATE scheduled_tasks SET status='fired', fired_at=? WHERE id=?",
            (now, r["id"]))
        alerts.append(text)
        log_event("cron_fired", kind=r["kind"], id=r["id"],
                  fire_at=r["fire_at"],
                  msg=f"定时提醒响了：{text[:40]}")
    if alerts:
        from app.proactive.settings import set_setting
        set_setting("cron_alert",
                    json.dumps(alerts, ensure_ascii=False), dbx)
    dbx.conn().commit()
    return {"fired": len(rows)}
