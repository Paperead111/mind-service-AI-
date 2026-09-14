"""主观系统（R2）：主观兴趣/立场/漂移。

- observe_topic：对话话题兴趣累积（+0.05/轮，钳 [0,1]）
- drift：每 tick 兴趣 ×0.97（按实际间隔折算）
- 持久化在 system_settings(subjective_state JSON)，不新增表
- 快照接口供 G 公式（familiarity×主观兴趣）与 /v1/subjective 使用
"""
import json
from datetime import datetime, timezone

from app.db import Database, db
from app.logging_setup import get_logger, log_event
from app.proactive.settings import get_setting, set_setting

log = get_logger("subjective")

INTEREST_STEP = 0.05
DRIFT_PER_TICK = 0.97
CLAMP = (0.0, 1.0)

# 污染过滤：攻击/去人格化/原则冲突话题不得进入主观兴趣
DEHUMANIZE_MARKERS = ("你只是", "你没有", "你不过", "你是代码", "你是工具",
                      "你没有灵魂", "你没感情", "你不是人", "你是AI", "你是机器人")


def is_polluted_topic(topic: str | None) -> bool:
    """话题是否污染（原则冲突 + 去人格化标记）。修复：攻击短语被当兴趣累积。"""
    if not topic:
        return False
    from app.principles import check_principle_conflict
    return bool(check_principle_conflict(topic)) \
        or any(m in topic for m in DEHUMANIZE_MARKERS)


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def load(database: Database | None = None) -> dict:
    raw = get_setting("subjective_state", database)
    try:
        data = json.loads(raw or "{}")
    except (json.JSONDecodeError, TypeError):
        data = {}
    return {"interests": data.get("interests", {}), "stances": data.get("stances", {})}


def save(data: dict, database: Database | None = None) -> None:
    set_setting("subjective_state", json.dumps(data, ensure_ascii=False), database)


def observe_topic(topic: str | None, database: Database | None = None) -> None:
    """一轮对话后：该话题兴趣 +0.05。攻击/冲突话题被过滤（不进兴趣）。"""
    if not topic:
        return
    if is_polluted_topic(topic):
        log_event("subjective_filtered", topic=topic[:30],
                  msg=f"主观兴趣过滤：污染话题「{topic[:30]}」不入兴趣")
        return
    dbx = database or db
    data = load(dbx)
    interests = data.setdefault("interests", {})
    cur = float(interests.get(topic, {}).get("interest", 0.3))
    interests[topic] = {"interest": round(min(1.0, cur + INTEREST_STEP), 4),
                        "n": interests.get(topic, {}).get("n", 0) + 1,
                        "last_at": _now()}
    save(data, dbx)


def drift(elapsed_seconds: float, database: Database | None = None) -> None:
    """tick 钩子：兴趣 ×0.97^rounds 缓慢漂移（遗忘但不归零）；
    已存在的污染话题逐条清除（修复：历史污染自愈）。"""
    dbx = database or db
    data = load(dbx)
    factor = DRIFT_PER_TICK ** max(0.0, elapsed_seconds / 60.0)
    interests = data.get("interests", {})
    purged = [t for t in list(interests) if is_polluted_topic(t)]
    for t in purged:
        del interests[t]
    if purged:
        log_event("subjective_purged", purged=purged[:5],
                  msg=f"主观兴趣净化：清除 {len(purged)} 条污染话题")
    for topic, item in interests.items():
        item["interest"] = round(max(0.02, float(item.get("interest", 0.3)) * factor), 4)
    save(data, dbx)


def snapshot(database: Database | None = None) -> dict:
    """供 G 公式/参数包用：{top_topic, interest}（污染话题不参与排名）。"""
    data = load(database)
    interests = {t: v for t, v in data.get("interests", {}).items()
                 if not is_polluted_topic(t)}
    if not interests:
        return {"top_topic": None, "interest": 0.0}
    top = max(interests, key=lambda t: interests[t].get("interest", 0))
    return {"top_topic": top, "interest": round(float(interests[top]["interest"]), 4)}
