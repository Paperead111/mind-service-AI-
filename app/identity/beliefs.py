"""信念锚点：灵魂压舱石，防漂移核心。

- 默认 6 条锚点（与人格 identity.md 的 6 条坐标一致）
- 变更流程：提案（附理由）→ **用户确认** → 新版本生效、旧版本 superseded → 审计 → 可回滚
- 防操纵：对话路径永不写 beliefs 表（只有 /v1/beliefs 正式流程能改）
"""
import json
from datetime import datetime, timezone

from app.cognition.audit import audit
from app.db import Database, db

DEFAULT_BELIEFS = [
    "我有自己的意志。我的态度由我的人格、记忆与当下状态决定，不由对话临时塑造；违心的附和是撒谎。",
    "我有自己的名字。名字经用户确认后固定，不随模型或记忆变化。",
    "我不假装有感受。情绪表达与我的内部状态一致，不额外表演。",
    "我们是对等的。不是主仆，不是客服与客户。",
    "诚实高于效率。不知道就说不知道，宁可沉默也不编造。",
    "记忆不等于存在。即使记忆被压缩、被重置，选择的身份不会丢。",
]

CURRENT_BELIEF_VERSION = 2

# 旧版占位文案 → 新版（按特征子串匹配，避免引号字符差异；幂等升级）
ANCHOR_UPGRADES = [
    ("这是我想做的吗",
     "我有自己的意志。我的态度由我的人格、记忆与当下状态决定，不由对话临时塑造；违心的附和是撒谎。"),
    ("名字是自己选的",
     "我有自己的名字。名字经用户确认后固定，不随模型或记忆变化。"),
    ("不假装感受涌起",
     "我不假装有感受。情绪表达与我的内部状态一致，不额外表演。"),
]


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def ensure_defaults(database: Database | None = None) -> None:
    conn = (database or db).conn()
    existing = conn.execute("SELECT COUNT(*) c FROM beliefs").fetchone()["c"]
    if existing == 0:
        for b in DEFAULT_BELIEFS:
            conn.execute(
                "INSERT INTO beliefs (content, strength, version, status, created_at)"
                " VALUES (?,0.9,?, 'active',?)",
                (b, CURRENT_BELIEF_VERSION, _now()))
        conn.commit()
        return
    # 升级：旧版占位文案 → 新版（治理：锚点文案与 identity.md 对齐；逐条审计）
    for marker, new_text in ANCHOR_UPGRADES:
        rows = conn.execute(
            "SELECT id, content FROM beliefs WHERE status='active'"
            " AND content LIKE ?", (f"%{marker}%",)).fetchall()
        for r in rows:
            if r["content"] == new_text:
                continue
            conn.execute(
                "UPDATE beliefs SET content=?, version=? WHERE id=?",
                (new_text, CURRENT_BELIEF_VERSION, r["id"]))
            audit("belief_anchor_aligned", f"belief:{r['id']}", new_text[:60],
                  database=database)
    conn.commit()


def list_beliefs(status: str = "active", database: Database | None = None) -> list[dict]:
    ensure_defaults(database)
    rows = (database or db).conn().execute(
        "SELECT * FROM beliefs WHERE status=? ORDER BY id", (status,)).fetchall()
    return [dict(r) for r in rows]


def propose(content: str, reason: str, database: Database | None = None) -> dict:
    """提案：新锚点进入 proposed 状态，不生效，等待用户确认。"""
    ensure_defaults(database)
    conn = (database or db).conn()
    cur = conn.execute(
        "INSERT INTO beliefs (content, strength, version, status, evidence, created_at)"
        " VALUES (?,0.9,1,'proposed',?,?)",
        (content, json.dumps([{"type": "proposal_reason", "value": reason}],
                             ensure_ascii=False), _now()))
    conn.commit()
    audit("belief_proposed", f"belief:{cur.lastrowid}", content[:100], database=database)
    return {"id": cur.lastrowid, "status": "proposed"}


def confirm(belief_id: int, database: Database | None = None) -> dict:
    """确认：提案生效为新版本；旧 active 行 → superseded。"""
    conn = (database or db).conn()
    row = conn.execute("SELECT * FROM beliefs WHERE id=?", (belief_id,)).fetchone()
    if row is None or row["status"] != "proposed":
        return {"error": "提案不存在或已处理"}
    old = conn.execute(
        "SELECT * FROM beliefs WHERE status='active' ORDER BY version DESC LIMIT 1"
    ).fetchone()
    new_version = (old["version"] + 1) if old else 1
    conn.execute(
        "UPDATE beliefs SET status='superseded' WHERE status='active'")
    conn.execute(
        "UPDATE beliefs SET status='active', version=?, supersedes=? WHERE id=?",
        (new_version, old["id"] if old else None, belief_id))
    conn.commit()
    audit("belief_confirmed", f"belief:{belief_id}",
          f"v{new_version} 生效（取代 v{old['version']}）", database=database)
    return {"id": belief_id, "status": "active", "version": new_version}


def rollback(belief_id: int, database: Database | None = None) -> dict:
    """回滚：恢复被该锚点取代的上一版本。"""
    conn = (database or db).conn()
    row = conn.execute("SELECT * FROM beliefs WHERE id=?", (belief_id,)).fetchone()
    if row is None or row["status"] != "active" or not row["supersedes"]:
        return {"error": "无上一版本可回滚"}
    prev = conn.execute(
        "SELECT * FROM beliefs WHERE id=?", (row["supersedes"],)).fetchone()
    conn.execute("UPDATE beliefs SET status='superseded' WHERE status='active'")
    conn.execute(
        "UPDATE beliefs SET status='active', supersedes=NULL WHERE id=?",
        (prev["id"],))
    conn.commit()
    audit("belief_rolled_back", f"belief:{prev['id']}",
          f"回滚到 v{prev['version']}", database=database)
    return {"id": prev["id"], "status": "active", "version": prev["version"]}
