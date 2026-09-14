"""记忆写入层。

四层记忆 + 对话落库 + 记忆索引：
- 情景 episodic_memories（内容+摘要+标签+重要度）
- 语义 semantic_memories（事实+置信度+来源+证据数）
- 情绪 emotional_memories（事件+情绪+强度；强度>80 → 闪光灯权重 2.0）
- 工作记忆 working_memory（4 槽，LRU + 优先级遗忘，会话结束可清空）

永不删除：本模块不提供任何 DELETE；"忘掉" = archive() 只打 archived 标记。
"""
import json
from datetime import datetime, timedelta, timezone

from app.db import Database, db
from app.logging_setup import get_logger

log = get_logger("memory")

PRIORITY_ORDER = {"低": 0, "中": 1, "高": 2}
FLASHBULB_THRESHOLD = 80.0   # 强度超过 → 闪光灯记忆权重 2.0
FLASHBULB_WEIGHT = 2.0
TURN_DEDUPE_SECONDS = 60     # 同一句用户话 60 秒内不重复写情景记忆


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class MemoryStore:
    def __init__(self, database: Database | None = None):
        self.db = database or db

    # ---------- 对话落库 ----------

    def log_conversation(self, role, content, session_id="local",
                         emotion=None, intensity=None, topic=None,
                         is_degraded: int = 0) -> int:
        cur = self.db.conn().execute(
            "INSERT INTO conversations (session_id, role, content, emotion, intensity, topic,"
            " is_degraded, ts) VALUES (?,?,?,?,?,?,?,?)",
            (session_id, role, content, emotion, intensity, topic, is_degraded, _now()),
        )
        self.db.conn().commit()
        return cur.lastrowid

    # ---------- 情景记忆 ----------

    def add_episodic(self, content, summary=None, tags=None, importance=0.5) -> int:
        cur = self.db.conn().execute(
            "INSERT INTO episodic_memories (content, summary, tags, importance, created_at)"
            " VALUES (?,?,?,?,?)",
            (content, summary, json.dumps(tags or [], ensure_ascii=False), importance, _now()),
        )
        self.db.conn().commit()
        return cur.lastrowid

    def remember_turn(self, user_text, reply, topic=None, emotion=None,
                      intensity=None, is_degraded: int = 0,
                      importance: float | None = None) -> int | None:
        """每轮对话写一条情景记忆（对话摘要）——修复"记忆库是空的"。

        背景：conversations 表每轮都在写，但 recall() 只查 episodic/semantic，
        普通对话两个入口都不写 → 检索永远返回空，主动系统来源证明必失败。
        本方法让普通对话也落进 episodic（方案 B：写入侧补齐，recall 不变）。

        - 降级轮回声不写（占位文本不是记忆）
        - 60 秒内同一句用户话不重复写（重生成/重试防重）
        - importance：碎片 0.35 / 普通 0.5 / 深轮 0.75
        """
        if is_degraded or not (user_text or "").strip():
            return None
        summary = (user_text or "").strip()[:120]
        conn = self.db.conn()
        last = conn.execute(
            "SELECT summary, created_at FROM episodic_memories"
            " ORDER BY id DESC LIMIT 1").fetchone()
        if last is not None and (last["summary"] or "") == summary:
            try:
                age = (datetime.now(timezone.utc).astimezone()
                       - datetime.fromisoformat(last["created_at"])).total_seconds()
            except (ValueError, TypeError):
                age = 999
            if age < TURN_DEDUPE_SECONDS:
                return None
        if importance is None:
            deep = len(user_text or "") >= 40 or (intensity or 0) >= 60
            importance = 0.75 if deep else (0.35 if len(summary) < 6 else 0.5)
        tags = [t for t in (topic, emotion) if t]
        content = f"对方：{(user_text or '')[:200]}\n她：{(reply or '')[:200]}"
        mem_id = self.add_episodic(content, summary=summary, tags=tags,
                                   importance=importance)
        from app.logging_setup import log_event
        log_event("memory_turn", mem_id=mem_id, importance=importance,
                  topic=topic, msg=f"情景记忆写入 #{mem_id}（{summary[:20]}…）")
        return mem_id

    # ---------- 语义记忆 ----------

    def add_semantic(self, fact, confidence=0.5, source=None,
                     hook: bool = True, node_name: str | None = None) -> int:
        cur = self.db.conn().execute(
            "INSERT INTO semantic_memories (fact, confidence, source, created_at)"
            " VALUES (?,?,?,?)",
            (fact, confidence, source, _now()),
        )
        self.db.conn().commit()
        if hook:
            from app.cognition.hooks import hook_semantic  # 延迟导入防循环
            hook_semantic(fact, confidence, self.db, node_name=node_name)
        return cur.lastrowid

    # ---------- 情绪记忆（闪光灯） ----------

    def add_emotional(self, event, emotion, intensity) -> int:
        weight = FLASHBULB_WEIGHT if intensity >= FLASHBULB_THRESHOLD else 1.0
        cur = self.db.conn().execute(
            "INSERT INTO emotional_memories (event, emotion, intensity, weight, created_at)"
            " VALUES (?,?,?,?,?)",
            (event, emotion, intensity, weight, _now()),
        )
        self.db.conn().commit()
        if weight == FLASHBULB_WEIGHT:
            log.info("闪光灯记忆固化：%s（%s %.0f）", event[:30], emotion, intensity)
        from app.cognition.hooks import hook_emotional  # 延迟导入防循环
        hook_emotional(event, emotion, intensity, self.db)
        return cur.lastrowid

    # ---------- 工作记忆（4 槽 LRU） ----------

    def set_working(self, wm_type, content, priority="中") -> int:
        """写入 4 槽工作记忆：有空槽填空槽；满了按"低优先级+最久未用"淘汰。"""
        now = _now()
        conn = self.db.conn()
        rows = conn.execute(
            "SELECT slot, priority, last_access FROM working_memory ORDER BY slot"
        ).fetchall()
        if len(rows) < 4:
            slot = next(s for s in range(1, 5) if s not in {r["slot"] for r in rows})
        else:
            victim = min(rows, key=lambda r: (PRIORITY_ORDER.get(r["priority"], 1), r["last_access"]))
            slot = victim["slot"]
            log.debug("工作记忆淘汰槽 %d（%s）", slot, victim["priority"])
        conn.execute(
            "INSERT INTO working_memory (slot, wm_type, content, priority, last_access)"
            " VALUES (?,?,?,?,?)"
            " ON CONFLICT(slot) DO UPDATE SET wm_type=excluded.wm_type,"
            " content=excluded.content, priority=excluded.priority, last_access=excluded.last_access",
            (slot, wm_type, content, priority, now),
        )
        conn.commit()
        return slot

    def clear_working(self) -> None:
        self.db.conn().execute("DELETE FROM working_memory")  # 会话级，允许清空
        self.db.conn().commit()

    def refresh_working_context(self, topic: str | None = None,
                                goal: str | None = None,
                                mood: str | None = None,
                                pending: str | None = None) -> int:
        """主链路每轮刷新 4 槽工作记忆（修复：set_working 从未被调用）。

        槽位固定语义：1 话题 / 2 目标 / 3 情绪 / 4 未完结线索；空内容则清空该槽。
        返回写入的槽位数。
        """
        slots = ((1, "话题", topic, "中"), (2, "目标", goal, "高"),
                 (3, "情绪", mood, "中"), (4, "未完结", pending, "高"))
        conn = self.db.conn()
        now = _now()
        written = 0
        for slot, wm_type, content, priority in slots:
            if content:
                conn.execute(
                    "INSERT INTO working_memory (slot, wm_type, content, priority,"
                    " last_access) VALUES (?,?,?,?,?)"
                    " ON CONFLICT(slot) DO UPDATE SET wm_type=excluded.wm_type,"
                    " content=excluded.content, priority=excluded.priority,"
                    " last_access=excluded.last_access",
                    (slot, wm_type, str(content)[:120], priority, now))
                written += 1
            else:
                conn.execute("DELETE FROM working_memory WHERE slot=?", (slot,))
        conn.commit()
        return written

    # ---------- 永不删除：只归档 ----------

    def archive(self, mem_id: int) -> None:
        """'忘掉这件事' = 打 archived 标记，物理不删除（原则 8）。"""
        self.db.conn().execute(
            "UPDATE episodic_memories SET archived=1 WHERE id=?", (mem_id,)
        )
        self.db.conn().commit()
        log.info("记忆归档（非删除）：episodic #%d", mem_id)

    # ---------- 记忆索引 ----------

    def promote_to_index(self, topic: str, ref: str) -> None:
        conn = self.db.conn()
        conn.execute(
            "INSERT INTO memory_index (topic, ref, promote_count, created_at)"
            " VALUES (?,?,1,?)"
            " ON CONFLICT(topic) DO UPDATE SET promote_count=promote_count+1, ref=excluded.ref",
            (topic, ref, _now()),
        )
        conn.commit()
