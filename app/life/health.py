# -*- coding: utf-8 -*-
"""参数健康度 · 每日体检报告：参数没有维护机制 = 输入被清零/污染却没人知道。

检查项（每项对应一类已知病灶）：
- 目标空转：active 目标超 max_tolerable_idle_hours
- curiosity 饱和：≥0.95（nudge 只加不减的历史病）
- 主观兴趣污染：攻击/冲突话题进了 interests
- 话题轨迹垃圾：trail 里的 topic 是整句问句/超长串
- 主动预算越界：proactive_daily_budget 超出 [1,200]
- 认知信号：pe3 低于基线（思考项被压制的前兆）

每天（按日期门控）由 life loop 钩子跑一次并写 life_log(daily_health)；
/v1/health/report 端点可随时人工触发（不门控）。
"""
from datetime import datetime, timedelta, timezone

from app.db import Database, db
from app.logging_setup import log_event


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _today() -> str:
    return datetime.now(timezone.utc).astimezone().date().isoformat()


def daily_health_check(database: Database | None = None) -> dict:
    dbx = database or db
    issues: list[str] = []

    # 1 目标空转
    from app.life.goal_loop import idle_goals
    idle = idle_goals(dbx)
    if idle:
        worst = max(g["idle_hours"] for g in idle)
        issues.append(f"目标空转 {len(idle)} 个（最长 {worst}h）")

    # 2 curiosity 饱和
    from app.decisions.drives import DriveSystem
    curiosity = float(DriveSystem(dbx).state()["curiosity"])
    if curiosity >= 0.95:
        issues.append(f"curiosity 饱和（{curiosity}）")

    # 3 主观兴趣污染
    from app.emotion.subjective import is_polluted_topic, load
    polluted = [t for t in load(dbx).get("interests", {})
                if is_polluted_topic(t)]
    if polluted:
        issues.append(f"主观兴趣污染 {len(polluted)} 条：{polluted[0][:20]}…")

    # 4 话题轨迹垃圾
    from app.discourse.flow import DiscourseFlow
    topics = [t.get("topic") for t in DiscourseFlow(dbx).trail() if t.get("topic")]
    garbage = [t for t in topics
               if len(t) > 16 or any(q in t for q in ("吗", "呢", "？", "?"))]
    if garbage:
        issues.append(f"话题轨迹垃圾 {len(garbage)} 条")

    # 5 主动预算越界
    from app.proactive.settings import get_setting
    try:
        budget_ok = 1 <= int(get_setting("proactive_daily_budget", dbx) or 20) <= 200
    except ValueError:
        budget_ok = False
    if not budget_ok:
        issues.append("主动预算越界")

    # 6 认知信号基线
    from app.decisions.simulate import PE_FLOOR
    row = dbx.conn().execute(
        "SELECT MAX(pred_error) m FROM graph_edges").fetchone()
    pe3 = float(row["m"] or 0.0) if row else 0.0
    if pe3 < PE_FLOOR:
        issues.append(f"困惑项近零（pe3={pe3}），认知效用靠基线撑")

    metrics = _metrics(dbx)
    result = {"date": _today(), "ok": not issues, "issues": issues,
              "metrics": metrics}
    log_event("daily_health", ok=result["ok"], issues=issues,
              **{f"m_{k}": v for k, v in metrics.items()},
              msg=f"每日体检：{'健康' if result['ok'] else f'{len(issues)} 项异常'}")
    return result


def _metrics(database: Database) -> dict:
    """观察指标（不是异常，是给调阈值用的读数）：
    插话/主动频次 24h + 图生长 1h —— 观察"20 分钟插话阈值是否偏小"就看 interjection_24h。
    """
    now = datetime.now(timezone.utc).astimezone()
    since = (now - timedelta(hours=24)).isoformat(timespec="seconds")
    since_1h = (now - timedelta(hours=1)).isoformat(timespec="seconds")
    conn = database.conn()

    def _count(sql, args=()):
        try:
            return int(conn.execute(sql, args).fetchone()["c"])
        except Exception:
            return 0

    return {
        "interjection_24h": (
            _count("SELECT COUNT(*) c FROM shadow_log"
                   " WHERE trigger_type='interjection' AND ts >= ?", (since,))
            + _count("SELECT COUNT(*) c FROM proactive_sent"
                     " WHERE trigger_type='interjection' AND ts >= ?", (since,))),
        "proactive_24h": (
            _count("SELECT COUNT(*) c FROM shadow_log WHERE ts >= ?", (since,))
            + _count("SELECT COUNT(*) c FROM proactive_sent WHERE ts >= ?", (since,))),
        "graph_grown_1h": _count(
            "SELECT COUNT(*) c FROM audit_log WHERE action='graph_grow_auto'"
            " AND ts >= ?", (since_1h,)),
    }


def daily_health_tick(elapsed_seconds: float, database: Database | None = None) -> dict:
    """life loop 钩子：每天跑一次（按日期门控）。"""
    from app.proactive.settings import get_setting, set_setting
    dbx = database or db
    if get_setting("last_health_check_date", dbx) == _today():
        return {"skipped": "already_today"}
    set_setting("last_health_check_date", _today(), dbx)
    return daily_health_check(dbx)
