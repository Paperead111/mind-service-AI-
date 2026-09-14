"""触发器评估（纯规则、零 LLM）。

返回候选列表，每项：{type, conf, priority, can_break_cooldown, hint}
冷启动保护：历史数据不足的触发器不产出候选（如沉默/情绪类）。
"""
from datetime import datetime, timedelta
from statistics import mean
from zoneinfo import ZoneInfo

from app.db import Database, db

TZ = ZoneInfo("Asia/Shanghai")

NEGATIVE_EMOTIONS = ("难过", "悲伤", "愤怒", "恐惧", "焦虑", "生气", "低落", "沮丧", "害怕")

PRIORITY = {
    "time-night": "中", "time-day": "低", "silence": "中",
    "emotion-shift": "高", "highlight": "高",
    "return-1h": "低", "return-6h": "低", "return-24h": "中", "return-over": "高",
    "knowledge-gap": "低", "associative": "低",
}

EMOTION_COOLDOWN_BREAK = "emotion-shift"  # 可越过冷却的触发器


def _local_now() -> datetime:
    return datetime.now(TZ)


def _conf(trigger_type: str, database: Database) -> float:
    row = database.conn().execute(
        "SELECT conf FROM triggers WHERE type=?", (trigger_type,)
    ).fetchone()
    return row["conf"] if row else 0.5


def _last_user_at(database: Database) -> datetime | None:
    from app.proactive.settings import get_setting
    v = get_setting("last_user_message_at", database)
    if not v:
        return None
    try:
        return datetime.fromisoformat(v)
    except ValueError:
        return None


def _user_intervals_minutes(database: Database, n: int = 8) -> list[float]:
    """最近 n 条用户消息的相邻间隔（分钟），用于'异常沉默'判定。"""
    rows = database.conn().execute(
        "SELECT ts FROM conversations WHERE role='user' ORDER BY ts DESC LIMIT ?", (n,)
    ).fetchall()
    times = [datetime.fromisoformat(r["ts"]) for r in reversed(rows)]
    return [(b - a).total_seconds() / 60 for a, b in zip(times, times[1:])]


def _recent_user_emotions(database: Database, n: int = 3):
    rows = database.conn().execute(
        "SELECT emotion, intensity FROM conversations WHERE role='user'"
        " AND emotion IS NOT NULL AND intensity IS NOT NULL"
        " ORDER BY ts DESC LIMIT ?", (n,)
    ).fetchall()
    return [(r["emotion"], float(r["intensity"])) for r in rows]


def evaluate_triggers(now: datetime | None = None,
                      database: Database | None = None) -> list[dict]:
    dbx = database or db
    now = now or _local_now()
    out: list[dict] = []

    # ① 时间模式（无需历史数据）
    if now.hour >= 22 or now.hour < 2:
        out.append({"type": "time-night", "conf": _conf("time-night", dbx),
                    "priority": "中", "hint": "深夜时段"})
    elif 9 <= now.hour < 18:
        out.append({"type": "time-day", "conf": _conf("time-day", dbx),
                    "priority": "低", "hint": "白天时段"})

    # ② 异常沉默（需 ≥3 次互动数据）
    last = _last_user_at(dbx)
    intervals = _user_intervals_minutes(dbx)
    if last is not None and len(intervals) >= 3:
        avg = mean(intervals)
        gap = (now - last).total_seconds() / 60
        if avg > 0 and gap > 2 * avg:
            out.append({"type": "silence", "conf": _conf("silence", dbx),
                        "priority": "中", "hint": f"超过 2 倍平均间隔（{gap:.0f} 分钟未出现）"})

    # ③ 情绪转变 / 高光时刻（需 ≥3 条情绪数据）
    emos = _recent_user_emotions(dbx)
    if len(emos) >= 3:
        negatives = [(e, i) for e, i in emos if e in NEGATIVE_EMOTIONS and i > 60]
        if len(negatives) >= 2:
            out.append({"type": "emotion-shift", "conf": _conf("emotion-shift", dbx),
                        "priority": "高", "can_break_cooldown": True,
                        "hint": "最近 3 条情绪 ≥2 负面且强度>60"})
        if any(i > 90 and e not in NEGATIVE_EMOTIONS for e, i in emos):
            out.append({"type": "highlight", "conf": _conf("highlight", dbx),
                        "priority": "高", "hint": "强度>90 的正面情绪时刻"})

    # ④ 用户回归（按离线时长分级）
    if last is not None:
        gap_min = (now - last).total_seconds() / 60
        if gap_min < 60:
            out.append({"type": "return-1h", "conf": _conf("return-1h", dbx),
                        "priority": "低", "hint": f"离线 {gap_min:.0f} 分钟"})
        elif gap_min < 360:
            out.append({"type": "return-6h", "conf": _conf("return-6h", dbx),
                        "priority": "低", "hint": f"离线 {gap_min/60:.1f} 小时"})
        elif gap_min < 1440:
            out.append({"type": "return-24h", "conf": _conf("return-24h", dbx),
                        "priority": "中", "hint": f"离线 {gap_min/60:.1f} 小时"})
        else:
            out.append({"type": "return-over", "conf": _conf("return-over", dbx),
                        "priority": "高", "hint": f"离线 {gap_min/1440:.1f} 天"})

    # ⑤ 知识缺口（语义记忆里有低置信度事实）
    gap_rows = dbx.conn().execute(
        "SELECT fact FROM semantic_memories WHERE archived=0 AND confidence < 0.5 LIMIT 1"
    ).fetchone()
    if gap_rows and last is not None and (now - last) < timedelta(hours=24):
        out.append({"type": "knowledge-gap", "conf": _conf("knowledge-gap", dbx),
                    "priority": "低", "hint": "有低置信度知识待补"})

    # ⑥ 联想激活：认知网络 P6 接入后启用（现在图空 → 不产出）
    return out
