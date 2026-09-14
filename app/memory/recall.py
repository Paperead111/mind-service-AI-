"""记忆检索：中文友好的 bigram-Jaccard 相似度 + 重要度 + 时间衰减。

向量检索适配器（embedding）为可插拔设计，装上本地 embedding 模型后
可替换 sim() 实现；当前无外部依赖即可用的字符 bigram 方案对中文同义改写
召回足够起步，且与爱丽丝 soul-archive 的 bigram-Jaccard 去重同源。
"""
import re
from datetime import datetime, timezone

from app.db import db
from app.logging_setup import get_logger

log = get_logger("memory")

RECALL_SCAN_LIMIT = 500   # 每类记忆最多扫描最近 N 条（防全表扫描）

# 功能字（虚词/助词/代词/常见功能动词）：抽内容词时先剔除，避免 bigram 跨界成垃圾词
FUNCTION_CHARS = set(
    "的了是我你他她它们这那个不在有就都也很还又和与把被让会能可以要想说问"
    "吗呢吧啊呀嘛哦嗯么什怎为哪几着过给对从到才只更最太真好像已经一直"
    "然后但是因为所以如果虽然可是而且并或与及等把将会需要应该"
    "聊请帮让给搞弄找拿试没删别再挺蛮叫")


def content_runs(text: str) -> list[str]:
    """按功能字切段，返回连续内容字串（"紫罗兰这个花的养法"→['紫罗兰','花养法']）。"""
    cleaned = re.sub(r"[\s，。！？、；：\u201c\u201d\u2018\u2019（）()【】\[\]…—]+", "", text or "")
    runs: list[str] = []
    cur = ""
    for ch in cleaned:
        if ch in FUNCTION_CHARS:
            if len(cur) >= 2:
                runs.append(cur)
            cur = ""
        else:
            cur += ch
    if len(cur) >= 2:
        runs.append(cur)
    return runs


def content_terms(text: str, min_len: int = 2, max_len: int = 6) -> list[str]:
    """内容词候选：**以整段内容串为单位**（2~max_len 字），只有超长段才拆 bigram。

    修复碎片：旧实现枚举内容串的所有 2~4 字子串，于是 "身份文件" 会产出
    "份文件"、"没想清楚" 会产出 "没想" 这类假词，并被长成图节点。
    新实现：整段即候选 → 消灭子串碎片；超长段才退化为 bigram。
    """
    terms: list[str] = []
    seen: set[str] = set()

    def _add(term: str) -> None:
        if len(term) >= min_len and term not in seen:
            seen.add(term)
            terms.append(term)

    for run in content_runs(text):
        if len(run) < min_len:
            continue
        if len(run) <= max_len:
            _add(run)
            continue
        _add(run[:max_len])                       # 长段先给"整段开头"
        for i in range(len(run) - 1):
            _add(run[i:i + 2])                    # 再给滑窗 bigram
    return terms


def _tokens(text: str) -> set[str]:
    # 标点清洗（\u 转义写中文引号：原写法里混入 ASCII 引号会导致隐式字符串拼接）
    t = re.sub(r"[\s，。！？、；：\u201c\u201d\u2018\u2019（）()【】\[\]…—]+", "", text or "")
    grams = {t[i:i + 2] for i in range(len(t) - 1)}
    grams.update(t)  # 单字也入集合，增强短词召回
    return grams


def jaccard(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _recency_decay(created_at: str | None) -> float:
    """1 天内 = 1.0，随天数衰减到 0.1 下限。"""
    if not created_at:
        return 0.5
    try:
        dt = datetime.fromisoformat(created_at)
        days = (datetime.now(timezone.utc).astimezone() - dt.astimezone()).total_seconds() / 86400
    except ValueError:
        return 0.5
    return max(0.1, 1.0 / (1.0 + days))


def recall(query: str, k: int = 5, database: "Database | None" = None) -> list[dict]:
    """混合打分检索：0.55×相似度 + 0.25×重要度 + 0.20×时间衰减。

    只扫描最近 RECALL_SCAN_LIMIT 条（情景/语义各一），防记忆增长后每次全表。
    """
    conn = (database or db).conn()
    eps = conn.execute(
        "SELECT id, content, summary, importance, created_at FROM episodic_memories"
        " WHERE archived=0 ORDER BY id DESC LIMIT ?", (RECALL_SCAN_LIMIT,)
    ).fetchall()
    sems = conn.execute(
        "SELECT id, fact, confidence, created_at FROM semantic_memories"
        " WHERE archived=0 ORDER BY id DESC LIMIT ?", (RECALL_SCAN_LIMIT,)
    ).fetchall()

    scored: list[dict] = []
    for r in eps:
        text = (r["content"] or "") + " " + (r["summary"] or "")
        score = (0.55 * jaccard(query, text)
                 + 0.25 * (r["importance"] or 0.5)
                 + 0.20 * _recency_decay(r["created_at"]))
        scored.append({
            "kind": "episodic", "id": r["id"], "content": r["content"][:200],
            "score": round(score, 4),
        })
    for r in sems:
        score = (0.55 * jaccard(query, r["fact"])
                 + 0.25 * (r["confidence"] or 0.5)
                 + 0.20 * _recency_decay(r["created_at"]))
        scored.append({
            "kind": "semantic", "id": r["id"], "content": r["fact"][:200],
            "score": round(score, 4),
        })

    scored.sort(key=lambda x: (-x["score"], -x["id"]))
    top = scored[:k]

    # 更新 last_access（记忆被想起）
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    for item in top:
        if item["kind"] == "episodic":
            conn.execute("UPDATE episodic_memories SET last_access=? WHERE id=?",
                         (now, item["id"]))
    conn.commit()
    return top


def recall_flashbulb(emotion: str | None = None, k: int = 3,
                     database: "Database | None" = None) -> list[dict]:
    """情绪匹配的闪光灯记忆（weight=2.0）优先召回。"""
    conn = (database or db).conn()
    if emotion:
        rows = conn.execute(
            "SELECT * FROM emotional_memories WHERE archived=0 AND emotion=?"
            " ORDER BY weight DESC, intensity DESC LIMIT ?",
            (emotion, k),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM emotional_memories WHERE archived=0"
            " ORDER BY weight DESC, intensity DESC LIMIT ?",
            (k,),
        ).fetchall()
    return [dict(r) for r in rows]
