"""主动对话：设置存取（system_settings 键值表）。"""
from app.db import Database, db
from app.logging_setup import log_event

DEFAULTS = {
    "proactive_enabled": "true",
    "shadow_mode": "true",           # 影子模式先行：默认只排练不真发
    "proactive_daily_budget": "20",
    "quiet_hours_start": "23:00",
    "quiet_hours_end": "08:00",
    "heartbeat_interval_seconds": "1800",
    "last_user_message_at": "",
    "conversation_grace_seconds": "600",  # 用户 10 分钟内说过话 → 心跳跳过
    # 对话中插话（asdf.md 二）：4 条规则的可调参数
    "last_interjection_at": "",
    "incubation_pending": "",                # 待消费的孵化信号（消费才清空）
    "interjection_min_gap_minutes": "20",    # 距上次插话 ≥N 分钟
    "interjection_min_user_gap_seconds": "180",  # 距用户最后一句 ≥N 秒（不抢话）
    "interjection_window_seconds": "60",     # 距她上一条回复 ≥N 秒（静默间隙）
}

BUDGET_MIN, BUDGET_MAX = 1, 200    # 主动对话每日预算合法区间（防 200000 级手滑）


def ensure_defaults(database: Database | None = None) -> None:
    conn = (database or db).conn()
    for k, v in DEFAULTS.items():
        conn.execute(
            "INSERT OR IGNORE INTO system_settings (key, value) VALUES (?,?)", (k, v)
        )
    conn.commit()


def get_setting(key: str, database: Database | None = None) -> str | None:
    conn = (database or db).conn()
    row = conn.execute(
        "SELECT value FROM system_settings WHERE key=?", (key,)
    ).fetchone()
    return row["value"] if row else None


def set_setting(key: str, value: str, database: Database | None = None) -> None:
    conn = (database or db).conn()
    conn.execute(
        "INSERT INTO system_settings (key, value) VALUES (?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()


def get_bool(key: str, database: Database | None = None) -> bool:
    return (get_setting(key, database) or "").lower() == "true"


def get_int(key: str, default: int, database: Database | None = None) -> int:
    try:
        return int(get_setting(key, database) or default)
    except ValueError:
        return default


def proactive_budget_per_day(database: Database | None = None) -> int:
    """主动对话每日预算：读取时钳制 [1,200]（越界值当场修回默认并留痕）。"""
    raw = get_setting("proactive_daily_budget", database)
    try:
        n = int(raw or 20)
    except (TypeError, ValueError):
        n = 20
    if not (BUDGET_MIN <= n <= BUDGET_MAX):
        log_event("proactive_sanitize", old=raw, new="20",
                  msg="主动预算越界，钳回默认 20")
        set_setting("proactive_daily_budget", "20", database)
        return 20
    return n


def sanitize(database: Database | None = None) -> bool:
    """启动体检：越界/非法的主动预算修回默认。返回是否修复。"""
    raw = get_setting("proactive_daily_budget", database)
    try:
        n = int(raw or 20)
    except (TypeError, ValueError):
        n = -1
    if BUDGET_MIN <= n <= BUDGET_MAX:
        return False
    set_setting("proactive_daily_budget", "20", database)
    log_event("proactive_sanitize", old=raw, new="20",
              msg=f"启动体检：主动预算越界（{raw}），已修回默认 20")
    return True
