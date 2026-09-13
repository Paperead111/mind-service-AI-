# -*- coding: utf-8 -*-
"""M-3 · 目标自动提取：从对话识别目标线索，同一线索 ≥2 次 → 生成提案。

- 线索 = 「我想/我要/我打算/目标是…」等标记后的短语（排除问句型）
- goal_proposals 表：hint → occurrences≥2 → proposed（待确认）
- 确认后落 goals 表（她真正的长期目标，参与决策 G 公式）
- 全程 life_log（goal_hint / goal_proposal 事件）
"""
import re

from app.db import Database, db
from app.logging_setup import log_event
from datetime import datetime, timezone

PROPOSE_AFTER = 2        # 同一线索出现 N 次 → 提案

GOAL_MARKERS = ("我想学", "我要学", "我想学会", "我要学会", "想学会",
                "我想", "我要", "我打算", "我希望", "我准备", "目标是",
                "计划是", "一定要", "得学会", "想养成", "要养成", "想拿下",
                "打算", "目标是")
ASK_MARKERS = ("知道", "问", "请教", "了解", "查一下", "查查", "看看",
               "确认", "打听", "问问")

_TAIL = re.compile(r"[\s，。！？、；：…—~·“”\"'（）()]+$")
_LEAD = re.compile(r"^[\s，。！？、；：…—~·“”\"'（）()]+")


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def normalize(text: str) -> str:
    """线索归一化：去空白与标点，便于跨轮匹配。"""
    return re.sub(r"[\s，。！？、；：…—~·“”\"'（）()]+", "", text or "").strip()


def extract_hint(text: str) -> str | None:
    """从一句话里抽目标线索；问句型（想知道/想问）不算目标。返回归一化线索或 None。"""
    for m in GOAL_MARKERS:
        pos = (text or "").find(m)
        if pos < 0:
            continue
        rest = (text or "")[pos + len(m):]
        rest = _TAIL.sub("", _LEAD.sub("", rest)).strip()
        if not rest:
            continue
        if any(rest.startswith(a) for a in ASK_MARKERS):
            continue   # 「我想知道/我要问」是提问不是目标
        # 取第一个停顿点之前的片段（「我想学英语，认真的」→「英语」）
        rest = re.split(r"[，。！？、；：]", rest)[0].strip()
        if len(rest) > 40:
            rest = rest[:40]
        norm = normalize(rest)
        if len(norm) >= 2:
            return norm
    return None


def record_hint(text: str, database: Database | None = None) -> dict | None:
    """记录一条线索；第 N 次出现升级为提案。返回 {hint, occurrences, status} 或 None。"""
    hint = extract_hint(text)
    if hint is None:
        return None
    conn = (database or db).conn()
    row = conn.execute(
        "SELECT * FROM goal_proposals WHERE hint=? ORDER BY id DESC LIMIT 1",
        (hint,)).fetchone()
    if row is None:
        cur = conn.execute(
            "INSERT INTO goal_proposals (hint, occurrences, proposed_goal,"
            " status, created_at) VALUES (?,1,?,'hint',?)",
            (hint, hint, _now()))
        conn.commit()
        log_event("goal_hint", hint=hint, occurrences=1,
                  msg=f"目标线索首次出现：{hint}")
        return {"id": cur.lastrowid, "hint": hint, "occurrences": 1,
                "status": "hint"}
    occ = (row["occurrences"] or 0) + 1
    status = row["status"]
    if occ >= PROPOSE_AFTER and status == "hint":
        status = "proposed"
        log_event("goal_proposal", hint=hint, occurrences=occ,
                  msg=f"目标提案生成（出现 {occ} 次）：{hint}")
    conn.execute(
        "UPDATE goal_proposals SET occurrences=?, status=?, proposed_goal=COALESCE("
        "proposed_goal, ?) WHERE id=?",
        (occ, status, hint, row["id"]))
    conn.commit()
    return {"id": row["id"], "hint": hint, "occurrences": occ, "status": status}


def proposals(database: Database | None = None) -> list[dict]:
    rows = (database or db).conn().execute(
        "SELECT * FROM goal_proposals WHERE status IN ('proposed','hint')"
        " ORDER BY status='proposed' DESC, occurrences DESC, id DESC").fetchall()
    return [dict(r) for r in rows]


def pending_proposals(database: Database | None = None) -> list[dict]:
    return [p for p in proposals(database) if p["status"] == "proposed"]


def confirm(proposal_id: int, database: Database | None = None) -> dict:
    """确认提案 → 落 goals 表（默认优先级 3、24h 容忍空转）。"""
    conn = (database or db).conn()
    row = conn.execute(
        "SELECT * FROM goal_proposals WHERE id=?", (proposal_id,)).fetchone()
    if row is None:
        return {"ok": False, "error": "提案不存在"}
    cur = conn.execute(
        "INSERT INTO goals (content, priority, progress, max_tolerable_idle_hours,"
        " last_progress_at, status) VALUES (?,3,0.0,24.0,?,'active')",
        (row["proposed_goal"] or row["hint"], _now()))
    conn.execute(
        "UPDATE goal_proposals SET status='confirmed', decided_at=? WHERE id=?",
        (_now(), proposal_id))
    conn.commit()
    log_event("goal_confirmed", hint=row["hint"], goal_id=cur.lastrowid,
              msg=f"目标提案已确认，落 goals：{row['hint']}")
    return {"ok": True, "goal_id": cur.lastrowid,
            "content": row["proposed_goal"] or row["hint"]}


def dismiss(proposal_id: int, database: Database | None = None) -> dict:
    conn = (database or db).conn()
    cur = conn.execute(
        "UPDATE goal_proposals SET status='dismissed', decided_at=? WHERE id=?"
        " AND status='proposed'", (_now(), proposal_id))
    conn.commit()
    if cur.rowcount == 0:
        return {"ok": False, "error": "提案不存在或已处理"}
    log_event("goal_dismissed", id=proposal_id, msg="目标提案已搁置")
    return {"ok": True}
