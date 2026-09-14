"""心跳引擎：主动对话决策链 9 步（除生成外全部纯规则、零 LLM）。

1 开关检查 → 2 触发器评估 → 3 来源证明 → 4 冷却 → 5 预算(20/天)
→ 6 静默时段 → 7 回归单条限制 → 8 生成(唯一 LLM) → 9 发送前自检 → 发送/影子
"""
import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.db import Database, db
from app.logging_setup import get_logger, log_event
from app.memory.recall import recall
from app.proactive.settings import get_bool, get_int, get_setting, set_setting
from app.proactive.triggers import evaluate_triggers

TZ = ZoneInfo("Asia/Shanghai")

COOLDOWN_MINUTES = {
    "time-night": 60, "time-day": 240, "silence": 240, "emotion-shift": 30,
    "highlight": 1440, "return-1h": 0, "return-6h": 60, "return-24h": 120,
    "return-over": 360, "knowledge-gap": 360, "associative": 120,
}

EMPTY_GREETINGS = {"在吗", "在吗？", "在吗?", "早上好", "早安", "吃了吗", "你好", "晚安"}

log = get_logger("proactive")


class HeartbeatEngine:
    def __init__(self, database: Database | None = None, persona_layer=None, llm=None,
                 on_send=None):
        self.db = database or db
        self.persona = persona_layer
        self.llm = llm  # DeepSeekClient；None 时生成阶段失败 → 丢弃不扣配额
        self.on_send = on_send  # 真发后的推送回调（WS 广播）

    # ---------- 决策链 9 步 ----------

    async def run(self, now: datetime | None = None, compose=None) -> dict:
        now = now or datetime.now(TZ)
        summary = {"skipped": None, "evaluated": 0, "sent": 0, "shadowed": 0,
                   "dropped_no_source": 0, "deferred": 0, "interjected": 0}

        # 第 1 步：开关检查（含"用户正在对话中"跳过）
        if not get_bool("proactive_enabled", self.db):
            summary["skipped"] = "主动对话已关闭"
            return summary
        # 盲区二：降级熔断（降级≥L1b → 跳过全部主动触发，不耗预算）
        from app.degradation.engine import degradation
        if degradation.proactive_blocked():
            summary["skipped"] = "降级熔断：降级≥L1b，跳过全部主动触发"
            log_event("proactive_blocked", msg="主动对话因降级熔断跳过（不耗日预算）")
            return summary
        grace = get_int("conversation_grace_seconds", 600, self.db)
        last = get_setting("last_user_message_at", self.db)
        last_dt = None
        if last:
            try:
                last_dt = datetime.fromisoformat(last)
            except ValueError:
                last_dt = None
            if last_dt and (now - last_dt).total_seconds() < grace:
                # 用户在对话中 → 不走外部主动 9 步链，走"对话中插话"分支
                return await self._interjection_run(now, compose, summary)
        ghost = last_dt is not None and (now - last_dt).total_seconds() > 86400

        # 第 2 步：触发器评估（纯规则）
        candidates = evaluate_triggers(now, self.db)
        summary["evaluated"] = len(candidates)

        # R7 孵化→心跳：静默规划预备信号 → 高优先级候选（零文本，只产生主动发起）
        # "消费才清空"：候选生成时不清理，只有真的发出/影子成稿才清（6 小时过期）
        notify_ts = get_setting("unread_notify", self.db)
        if notify_ts:
            try:
                age = (now - datetime.fromtimestamp(int(notify_ts), TZ)).total_seconds()
            except (ValueError, OSError):
                age = 1e9
            if 0 <= age < 21600:
                candidates.append({"type": "incubation", "conf": 0.8, "priority": "高",
                                   "hint": "预备信号：后台静默思考孵化了一个念头"})
                set_setting("incubation_pending", notify_ts, self.db)
            else:
                set_setting("unread_notify", "", self.db)   # 过期才清（避免念念不忘）

        # 静默时段排队补发：只补优先级最高且仍满足条件的那 1 条（防 bug 8）
        if not self._in_quiet_hours(now):
            await self._repay_top_deferred(now, compose, summary)

        sent_this_round = 0
        for c in sorted(candidates,
                        key=lambda x: (self._prio_num(x["priority"]), x["conf"]),
                        reverse=True):
            # 第 4 步：冷却检查（情绪关怀可越过冷却）
            if not c.get("can_break_cooldown") and self._in_cooldown(c["type"], now):
                continue
            # 第 5 步：日预算（仅统计已真发；恢复日 +3 补偿，仅当天；读取时钳 [1,200]）
            from app.degradation.engine import degradation
            from app.proactive.settings import proactive_budget_per_day
            if self._quota_used(now) >= degradation.proactive_bonus_quota(
                    proactive_budget_per_day(self.db)):
                log.info("日预算已用完，停止")
                break
            # 第 3 步：来源证明（无 source → 丢弃，硬规则）
            source = self._find_source(c, now)
            if source is None:
                summary["dropped_no_source"] += 1
                log.info("丢弃无来源候选：%s", c["type"])
                continue
            # 第 6 步：静默时段（高优先级放行，其余排队）
            if self._in_quiet_hours(now) and c["priority"] != "高":
                self._defer(c, source)
                summary["deferred"] += 1
                continue
            # 第 7 步：回归/幽灵单条限制（离线>24h → 本次最多 1 条）
            if sent_this_round >= 1 and (c["type"].startswith("return-")
                                         or c["type"] == "silence" or ghost):
                continue
            # 第 8 步：生成（唯一 LLM 调用；超时 10s 重试 1 次，失败不扣配额）
            message = await self._compose(c, source, compose)
            if message is None:
                continue
            # 第 9 步：发送前自检（规则）
            if not self._passes_selfcheck(c, message):
                log.info("自检不合格，丢弃：%s", c["type"])
                continue

            shadow = get_bool("shadow_mode", self.db)
            delivered = False
            if shadow:
                self._shadow(c, source, message)
                summary["shadowed"] += 1
                delivered = True
            elif self._send(c, source, message, now):
                summary["sent"] += 1
                sent_this_round += 1
                delivered = True
                if self.on_send:
                    try:
                        await self.on_send({"trigger": c["type"],
                                            "message": message})
                    except Exception as exc:
                        log.warning("主动推送失败：%s", exc)
            # 消费才清空：只有真的发/成稿，才清掉孵化信号与心流念头
            if delivered and c["type"] == "incubation":
                self._consume_incubation()
            self._mark_fired(c["type"], now)
        return summary

    # ---------- 各步实现 ----------

    def _consume_incubation(self) -> None:
        """消费才清空：孵化信号 + 心流念头在真正发出/成稿后清理。"""
        try:
            from app.life.flowjournal import latest_unsurfaced, mark_surfaced
            thought = latest_unsurfaced(self.db)
            if thought:
                mark_surfaced(thought["id"], self.db)
        except Exception:
            pass
        set_setting("incubation_pending", "", self.db)
        set_setting("unread_notify", "", self.db)

    # ---------- 对话中插话分支（asdf.md 二） ----------

    async def _interjection_run(self, now, compose, summary) -> dict:
        """用户在对话中时走的独立分支（不走触发器评估）。

        4 条规则：
        1 频率：距上次插话 ≥20 分钟 / 距用户最后一句 ≥180 秒 / 最近 5 轮内没插过
        2 时机：最近一条是她的回复，且已过去 ≥60 秒（静默间隙）
        3 内容源：未浮出的心流念头 → latent_intention → 高困惑边
        4 形态：LLM 现场生成一句补充，过 selfcheck + cohesion 后发送/影子
        """
        from app.config import settings
        if not settings.interjection_enabled:
            summary["skipped"] = "插话分支已关闭"
            return summary
        last_inj = get_setting("last_interjection_at", self.db)
        if last_inj:
            # 频率门槛（OR 语义，修复"时间没到 + 轮次没凑够"双重 AND 导致永不触发）：
            #   距上次插话 ≥N 分钟  → 允许（时间给了空间）
            #   或 上次插话后对方说了 ≥5 句 → 允许（聊够了就给一句）
            elapsed_ok = True
            turns = 0
            try:
                gap_min = int(get_setting("interjection_min_gap_minutes", self.db) or 20)
                elapsed_ok = (now - datetime.fromisoformat(last_inj)
                              >= timedelta(minutes=gap_min))
            except (ValueError, TypeError):
                elapsed_ok = True
            turns = self.db.conn().execute(
                "SELECT COUNT(*) c FROM conversations WHERE role='user' AND ts > ?",
                (last_inj,)).fetchone()["c"]
            if not (elapsed_ok or turns >= 5):
                summary["skipped"] = "插话频率：时间没到、也还没聊够 5 轮"
                return summary
        last_user = get_setting("last_user_message_at", self.db)
        if not last_user:
            summary["skipped"] = "插话：无对话上下文"
            return summary
        try:
            user_dt = datetime.fromisoformat(last_user)
        except ValueError:
            summary["skipped"] = "插话：对话时间不可读"
            return summary
        min_user_gap = int(get_setting("interjection_min_user_gap_seconds", self.db) or 180)
        if (now - user_dt).total_seconds() < min_user_gap:
            summary["skipped"] = "插话时机：对方刚说完，不抢话"
            return summary
        row = self.db.conn().execute(
            "SELECT role, ts FROM conversations ORDER BY id DESC LIMIT 1").fetchone()
        if row is None or row["role"] != "assistant":
            summary["skipped"] = "插话时机：最后一轮不是她的回复"
            return summary
        try:
            since_reply = (now - datetime.fromisoformat(row["ts"])).total_seconds()
        except ValueError:
            since_reply = 0.0
        window = int(get_setting("interjection_window_seconds", self.db) or 60)
        if since_reply < window:
            summary["skipped"] = "插话时机：她刚回复完，留一点静默"
            return summary
        from app.degradation.engine import degradation
        if degradation.proactive_blocked():
            summary["skipped"] = "插话：降级熔断"
            return summary
        if self._in_quiet_hours(now):
            summary["skipped"] = "插话：静默时段"
            return summary
        from app.proactive.settings import proactive_budget_per_day
        if self._quota_used(now) >= degradation.proactive_bonus_quota(
                proactive_budget_per_day(self.db)):
            summary["skipped"] = "插话：日预算已用完"
            return summary
        candidate, source = self._interjection_material()
        if candidate is None:
            summary["skipped"] = "插话：内容源为空（没有她自己的想法）"
            return summary
        message = await self._compose(candidate, source, compose)
        if message is None:
            summary["skipped"] = "插话：生成失败"
            return summary
        if not self._passes_selfcheck(candidate, message):
            summary["skipped"] = "插话：自检不合格"
            return summary
        from app.llm.cohesion_check import cohesion_check
        message, _issues = cohesion_check(message, [], None)
        shadow = get_bool("shadow_mode", self.db)
        if shadow:
            self._shadow(candidate, source, message)
            summary["shadowed"] += 1
        elif self._send(candidate, source, message, now):
            summary["sent"] += 1
            if self.on_send:
                try:
                    await self.on_send({"trigger": "interjection", "message": message})
                except Exception as exc:
                    log.warning("插话推送失败：%s", exc)
        # 消费：记录插话时刻 + 标记念头已浮出（消费才清空）
        set_setting("last_interjection_at", now.isoformat(timespec="seconds"), self.db)
        self._consume_incubation()
        summary["interjected"] = summary.get("interjected", 0) + 1
        log_event("interjection", mode="shadow" if shadow else "sent",
                  chars=len(message),
                  msg=f"对话中插话（{'影子' if shadow else '已发出'}）：{message[:40]}")
        return summary

    def _interjection_material(self) -> tuple[dict | None, str]:
        """插话内容源：未浮出的心流念头 → latent_intention → 高困惑边。"""
        from app.life.flowjournal import latest_unsurfaced
        thought = latest_unsurfaced(self.db)
        if thought:
            return ({"type": "interjection", "conf": 0.7, "priority": "中",
                     "hint": "你刚在后台想到一件事，想补一句"}, thought["content"])
        try:
            import json as _json
            latent = _json.loads(get_setting("latent_intentions", self.db) or "[]")
        except Exception:
            latent = []
        if latent:
            last = latent[-1] if isinstance(latent[-1], dict) else {}
            text = (last.get("topic") or last.get("edge") or "").strip()
            if text:
                return ({"type": "interjection", "conf": 0.6, "priority": "中",
                         "hint": "你在静默规划里留了个念头"}, text)
        row = self.db.conn().execute(
            "SELECT src, dst, pred_error FROM graph_edges"
            " ORDER BY pred_error DESC LIMIT 1").fetchone()
        if row and (row["pred_error"] or 0.0) >= 0.35:
            return ({"type": "interjection", "conf": 0.5, "priority": "中",
                     "hint": "你一直在想的一件事"},
                    f"{row['src']} 与 {row['dst']} 之间的关系")
        return None, ""

    def _in_quiet_hours(self, now: datetime) -> bool:
        start = get_setting("quiet_hours_start", self.db) or "23:00"
        end = get_setting("quiet_hours_end", self.db) or "08:00"
        hh, mm = (int(x) for x in start.split(":"))
        eh, em = (int(x) for x in end.split(":"))
        minutes = now.hour * 60 + now.minute
        s, e = hh * 60 + mm, eh * 60 + em
        return minutes >= s or minutes < e  # 跨天区间（23:00–08:00）

    def _in_cooldown(self, trigger_type: str, now: datetime) -> bool:
        row = self.db.conn().execute(
            "SELECT cooldown_until FROM triggers WHERE type=?", (trigger_type,)
        ).fetchone()
        if row and row["cooldown_until"]:
            try:
                if datetime.fromisoformat(row["cooldown_until"]) > now:
                    return True
            except ValueError:
                pass
        return False

    def _quota_used(self, now: datetime) -> int:
        today = now.strftime("%Y-%m-%d")
        row = self.db.conn().execute(
            "SELECT COUNT(*) c FROM proactive_sent WHERE ts LIKE ?", (today + "%",)
        ).fetchone()
        return row["c"]

    def _find_source(self, candidate: dict, now: datetime) -> str | None:
        """来源证明：从记忆库检索具体细节；找不到 → None（不发）。"""
        conn = self.db.conn()
        if candidate["type"].startswith("return") or candidate["type"] in ("time-night", "time-day", "silence"):
            row = conn.execute(
                "SELECT content, topic FROM conversations WHERE role='user'"
                " ORDER BY ts DESC LIMIT 1"
            ).fetchone()
            query = (row["content"] or "") if row else ""
        elif candidate["type"] in ("emotion-shift", "highlight"):
            row = conn.execute(
                "SELECT content FROM conversations WHERE role='user' AND emotion IS NOT NULL"
                " ORDER BY ts DESC LIMIT 1"
            ).fetchone()
            query = row["content"] if row else ""
        elif candidate["type"] == "knowledge-gap":
            row = conn.execute(
                "SELECT fact FROM semantic_memories WHERE archived=0 AND confidence<0.5 LIMIT 1"
            ).fetchone()
            query = row["fact"] if row else ""
        elif candidate["type"] == "incubation":
            # R7+D：来源优先取最近未浮出的心流念头，其次 latent_intention
            from app.life.flowjournal import latest_unsurfaced
            thought = latest_unsurfaced(self.db)
            if thought:
                query = thought["content"]
            else:
                try:
                    import json as _json
                    latent = _json.loads(get_setting("latent_intentions", self.db) or "[]")
                except Exception:
                    latent = []
                query = ""
                if latent:
                    last = latent[-1]
                    query = last.get("topic") or last.get("edge") or ""
        else:
            query = ""
        if not query.strip():
            return None
        results = recall(query, k=1, database=self.db)
        if not results or results[0]["score"] < 0.1:
            return None
        return results[0]["content"]

    def _defer(self, candidate: dict, source: str) -> None:
        self.db.conn().execute(
            "INSERT INTO proactive_deferred (trigger_type, source_ref, conf, priority, ts)"
            " VALUES (?,?,?,?,?)",
            (candidate["type"], source, candidate["conf"], candidate["priority"],
             datetime.now(TZ).isoformat(timespec="seconds")),
        )
        self.db.conn().commit()

    async def _repay_top_deferred(self, now, compose, summary) -> None:
        row = self.db.conn().execute(
            "SELECT * FROM proactive_deferred WHERE resolved=0"
            " ORDER BY CASE priority WHEN '高' THEN 0 WHEN '中' THEN 1 ELSE 2 END, ts LIMIT 1"
        ).fetchone()
        if row is None:
            return
        c = {"type": row["trigger_type"], "conf": row["conf"],
             "priority": row["priority"], "hint": "静默时段排队补发"}
        if self._in_cooldown(c["type"], now):
            return
        from app.degradation.engine import degradation
        from app.proactive.settings import proactive_budget_per_day
        if self._quota_used(now) >= degradation.proactive_bonus_quota(
                proactive_budget_per_day(self.db)):
            return
        message = await self._compose(c, row["source_ref"], compose)
        self.db.conn().execute(
            "UPDATE proactive_deferred SET resolved=1 WHERE id=?", (row["id"],)
        )
        self.db.conn().commit()
        if message and self._passes_selfcheck(c, message):
            shadow = get_bool("shadow_mode", self.db)
            if shadow:
                self._shadow(c, row["source_ref"], message)
                summary["shadowed"] += 1
            elif self._send(c, row["source_ref"], message, now):
                summary["sent"] += 1
            if c["type"] == "incubation":
                self._consume_incubation()
            self._mark_fired(c["type"], now)

    async def _compose(self, candidate, source, compose=None) -> str | None:
        """唯一 LLM 调用：超时 10s，重试 1 次；失败返回 None（不扣配额）。"""
        fn = compose or (self.llm.chat if self.llm else None)
        if fn is None:
            return None
        prompt = (
            f"你要主动对对方说一句话（触发器：{candidate['type']}，{candidate['hint']}）。\n"
            f"规则：不超过3句；必须引用这条记忆细节：{source}\n"
            "禁止空问候；禁止以'你还好吗'开头；像朋友说话，不像客服。"
        )
        messages = [{"role": "user", "content": prompt}]
        for attempt in range(2):
            try:
                if asyncio.iscoroutinefunction(fn):
                    text = await asyncio.wait_for(fn(messages), timeout=10)
                else:
                    text = await asyncio.wait_for(
                        asyncio.get_running_loop().run_in_executor(None, fn, messages),
                        timeout=10)
                return str(text).strip() or None
            except Exception as exc:
                log.warning("主动消息生成失败（第 %d 次）：%s", attempt + 1, exc)
        return None

    def _passes_selfcheck(self, candidate, message: str) -> bool:
        if self.persona and self.persona.selfcheck(message):
            return False
        if message.strip() in EMPTY_GREETINGS or len(message.strip()) < 4:
            return False  # 空问候
        if candidate["type"].startswith("return-") and "你还好吗" in message:
            return False  # 回归首条不问"你还好吗"
        return True

    def _shadow(self, candidate, source, message) -> None:
        self.db.conn().execute(
            "INSERT INTO shadow_log (trigger_type, source_ref, conf, planned_message, ts)"
            " VALUES (?,?,?,?,?)",
            (candidate["type"], source[:100], candidate["conf"], message,
             datetime.now(TZ).isoformat(timespec="seconds")),
        )
        self.db.conn().commit()
        log.info("影子模式记录：%s → %s", candidate["type"], message[:40])

    def _send(self, candidate, source, message, now) -> bool:
        key = f"{candidate['type']}:{now.strftime('%Y%m%d%H%M%S%f')}"
        try:
            self.db.conn().execute(
                "INSERT INTO proactive_sent (idempotency_key, trigger_type, source_ref,"
                " conf, message, ts) VALUES (?,?,?,?,?,?)",
                (key, candidate["type"], source[:100], candidate["conf"], message,
                 datetime.now(TZ).isoformat(timespec="seconds")),
            )
            self.db.conn().commit()
            log.info("主动消息已发送：%s → %s", candidate["type"], message[:40])
            return True
        except Exception as exc:  # 幂等键冲突等
            log.warning("发送落库失败：%s", exc)
            return False

    def _mark_fired(self, trigger_type: str, now: datetime) -> None:
        cooldown = COOLDOWN_MINUTES.get(trigger_type, 30)
        until = (now + timedelta(minutes=cooldown)).isoformat(timespec="seconds")
        self.db.conn().execute(
            "UPDATE triggers SET last_fired=?, cooldown_until=?, fire_count=fire_count+1"
            " WHERE type=?",
            (now.isoformat(timespec="seconds"), until, trigger_type),
        )
        self.db.conn().commit()

    @staticmethod
    def _prio_num(priority: str) -> int:
        return {"高": 2, "中": 1, "低": 0}.get(priority, 0)


def apply_feedback(trigger_type: str, response: str,
                   database: Database | None = None) -> dict:
    """反馈调参：negative/ignored −0.1；positive +0.05；连 3 正升档；连 2 负冷却。"""
    dbx = database or db
    row = dbx.conn().execute(
        "SELECT * FROM triggers WHERE type=?", (trigger_type,)
    ).fetchone()
    if row is None:
        return {"error": f"未知触发器：{trigger_type}"}
    conf, pos, neg = row["conf"], row["positive_streak"], row["negative_streak"]
    cooldown_until = row["cooldown_until"]
    if response in ("negative", "ignored"):
        conf -= 0.1
        neg, pos = neg + 1, 0
        if neg >= 2:
            cooldown_until = (datetime.now(TZ) + timedelta(minutes=30)).isoformat(
                timespec="seconds")
            conf -= 0.05
    elif response == "positive":
        conf += 0.05
        pos, neg = pos + 1, 0
        if pos >= 3:
            conf += 0.05
    conf = min(0.95, max(0.1, conf))
    dbx.conn().execute(
        "UPDATE triggers SET conf=?, positive_streak=?, negative_streak=?,"
        " cooldown_until=COALESCE(?, cooldown_until) WHERE type=?",
        (conf, pos, neg, cooldown_until, trigger_type),
    )
    dbx.conn().commit()
    return {"type": trigger_type, "conf": round(conf, 3),
            "positive_streak": pos, "negative_streak": neg}
