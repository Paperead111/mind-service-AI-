"""认知网络（存在图谱）：节点 + 边 + 深度 2 扩散检索。

节点 7 类：file / skill / person / concept / event / emotion / knowledge
边 15 种：contains / created / defines / implements / experienced / triggered /
          refines / feeds / complements / part_of / related_to / source_of /
          contradicts / realized / manifests
"""
import json
from datetime import datetime, timedelta, timezone

from app.db import Database, db
from app.logging_setup import get_logger, log_event

log = get_logger("cognition")

NODE_TYPES = ("file", "skill", "person", "concept", "event", "emotion", "knowledge")
EDGE_RELATIONS = ("contains", "created", "defines", "implements", "experienced",
                  "triggered", "refines", "feeds", "complements", "part_of",
                  "related_to", "source_of", "contradicts", "realized", "manifests")


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def add_node(ntype: str, name: str, meta: dict | None = None,
             database: Database | None = None) -> str:
    if ntype not in NODE_TYPES:
        raise ValueError(f"未知节点类型：{ntype}")
    conn = (database or db).conn()
    conn.execute(
        "INSERT OR IGNORE INTO graph_nodes (ntype, name, meta, created_at)"
        " VALUES (?,?,?,?)",
        (ntype, name, json.dumps(meta or {}, ensure_ascii=False), _now()),
    )
    conn.commit()
    return name


def add_edge(src: str, dst: str, relation: str, weight: float = 1.0,
             database: Database | None = None) -> None:
    if relation not in EDGE_RELATIONS:
        raise ValueError(f"未知边关系：{relation}")
    conn = (database or db).conn()
    conn.execute(
        "INSERT OR IGNORE INTO graph_edges (src, dst, relation, weight, created_at)"
        " VALUES (?,?,?,?,?)",
        (src, dst, relation, weight, _now()),
    )
    conn.commit()


def neighbors(name: str, depth: int = 2, database: Database | None = None) -> dict:
    """沿边扩散检索：深度默认 2（邻居的邻居），按权重降序返回。"""
    conn = (database or db).conn()
    current = {name}
    seen = set()
    collected: list[dict] = []
    for d in range(depth):
        frontier: set[str] = set()
        for n in current:
            if n in seen:
                continue
            seen.add(n)
            rows = conn.execute(
                "SELECT src, dst, relation, weight FROM graph_edges"
                " WHERE src=? OR dst=?", (n, n),
            ).fetchall()
            for r in rows:
                other = r["dst"] if r["src"] == n else r["src"]
                if other in seen:
                    continue  # 已访问节点不回灌
                collected.append({"from": n, "to": other,
                                  "relation": r["relation"], "weight": r["weight"],
                                  "depth": d + 1})
                frontier.add(other)
        current = frontier
    collected.sort(key=lambda x: (-x["depth"], -x["weight"]))
    # 更新访问痕迹（复习闭环用）
    now = _now()
    for c in collected:
        conn.execute(
            "UPDATE graph_nodes SET last_access=?, activation_count=activation_count+1"
            " WHERE name=?", (now, c["to"]),
        )
    conn.commit()
    return {"root": name, "neighbors": collected[:50]}


def stats(database: Database | None = None) -> dict:
    conn = (database or db).conn()
    nodes = conn.execute(
        "SELECT ntype, COUNT(*) c FROM graph_nodes GROUP BY ntype").fetchall()
    edges = conn.execute(
        "SELECT COUNT(*) c FROM graph_edges").fetchone()["c"]
    total = conn.execute("SELECT COUNT(*) c FROM graph_nodes").fetchone()["c"]
    # 生长可见度：最近 1 小时自动长出来的节点数（audit 记账）
    since = (datetime.now(timezone.utc).astimezone()
             - timedelta(hours=1)).isoformat(timespec="seconds")
    grown = conn.execute(
        "SELECT COUNT(*) c FROM audit_log WHERE action='graph_grow_auto' AND ts >= ?",
        (since,)).fetchone()["c"]
    return {"nodes": total, "edges": edges,
            "by_type": {r["ntype"]: r["c"] for r in nodes},
            "growth_rate_1h": {"nodes": grown, "edges": grown}}


# ---------- R4 活图：tick 钩子（循环生长 + 联想触发） ----------

HOT_THRESHOLD = 0.35          # 高困惑边阈值（原 0.5：种子边 0.3 永远够不着）
GROW_WINDOW_SECONDS = 300     # 生长取料窗口：最近 5 分钟对话
GROW_MIN_MESSAGES = 2         # 同一概念至少出现在 2 条消息里（防偶然词）
GROW_MIN_MESSAGES_WITHOUT_ANCHOR = 3   # 找不到真实锚点时要求更硬（3 条消息）
GROW_MAX_PER_TICK = 2         # 每 tick 最多长 2 个节点（防一轮爆 20 个噪音）
GROW_MAX_WORD_CHARS = 6       # 概念名最长字数（长段取证据最强的窗口）
GROW_NODE_CAP = 500           # 图容量上限
GROW_MATCH_THRESHOLD = 0.5    # jaccard ≥ 此值 → 命中已有节点（只加激活，不新长）
GROW_LINK_THRESHOLD = 0.3     # 0.3~0.5 = 已知概念的"弱连接" → 也不新建（防名词堆）
GROW_EDGE_WEIGHT = 0.6        # 新边权重（低，后续靠访问增强）
GROW_EDGE_PE = 0.15           # 新边 pred_error 初始值（低于种子边 0.3：
                              # "她刚听到的概念"困惑度应低于"她一直在意的事"，
                              # 否则会分流 G 公式对真正困惑边的注意力）

# 生长停用词（功能词，不是概念）
GROW_STOPWORDS = set(
    "的 了 是 我 你 他 她 它 们 这 那 个 在 有 不 没 就 都 很 也 还 又 和 与 把 被 让 "
    "会 能 可以 要 想 说 问 吗 呢 吧 啊 呀 嘛 哦 嗯 什么 怎么 为什么 多少 哪 几 "
    "一下 一个 现在 今天 明天 昨天 时候 事情 东西 觉得 认为 知道 应该 需要 因为 所以 "
    "但是 不过 然后 其实 就是 还是 真的 好像 可能 已经 一直 有点 比较 非常".split()
)


def _recent_material(database: Database, window_seconds: int = GROW_WINDOW_SECONDS) -> list[str]:
    """生长取料：最近窗口内的用户消息 + 她最近的回复（降级轮不算）。"""
    conn = database.conn()
    since = (datetime.now(timezone.utc).astimezone()
             - timedelta(seconds=window_seconds)).isoformat(timespec="seconds")
    rows = conn.execute(
        "SELECT role, content FROM conversations WHERE ts >= ? AND is_degraded=0"
        " ORDER BY id", (since,)).fetchall()
    return [r["content"] for r in rows if (r["content"] or "").strip()]


# 问句兜底：纯问句（"你知道你叫什么吗"）切完往往一个内容词都不剩，
# 于是"被问的那件事"永远不会入图。按问法映射到话题标签，作为兜底候选。
QUESTION_OBJECT_PATTERNS = (
    (("叫什么", "叫啥", "什么名字"), "名字"),
    (("是谁", "你是谁", "什么人"), "身份"),
    (("在哪", "在哪里", "哪儿"), "位置"),
    (("几点", "几号", "什么时间", "什么时候"), "时间"),
    (("多少钱", "价格", "贵不贵"), "价格"),
    (("为什么", "怎么会"), "原因"),
)


def _question_objects(texts: list[str]) -> dict[str, int]:
    """兜底候选：问句里"被问的事"（证据 = 提到该问法的消息条数）。"""
    counts: dict[str, int] = {}
    for t in texts:
        for patterns, label in QUESTION_OBJECT_PATTERNS:
            if any(p in t for p in patterns):
                counts[label] = counts.get(label, 0) + 1
    return counts


def _candidate_concepts(texts: list[str]) -> dict[str, int]:
    """抽候选概念：**bigram 算证据，整段内容串做节点名**。

    两段式（同时避开两类历史毛病）：
    ① bigram 跨界垃圾词（"兰这/个花"）→ 只拿 bigram 当"出现证据"，不拿它当词；
    ② 子串碎片（"份文件/没想"进图）→ 节点名一律取整段内容串（2~6 字）。
    再叠一条：若短词与长词证据相同，丢掉长词（"紫罗兰搬" ⊃ "紫罗兰" → 只留"紫罗兰"），
    避免把动词黏进概念名。
    """
    from app.memory.recall import content_runs
    bigram_hits: dict[str, int] = {}
    runs_per_text: list[list[str]] = []
    for t in texts:
        runs = [r for r in content_runs(t) if len(r) >= 2 and r not in GROW_STOPWORDS]
        runs_per_text.append(runs)
        seen_here: set[str] = set()
        for r in runs:
            for i in range(len(r) - 1):
                b = r[i:i + 2]
                if b in seen_here:
                    continue
                seen_here.add(b)
                bigram_hits[b] = bigram_hits.get(b, 0) + 1

    raw: dict[str, int] = {}
    for runs in runs_per_text:
        for r in runs:
            if len(r) <= GROW_MAX_WORD_CHARS:
                word = r
            else:
                # 超长段：取证据最强的 6 字窗口
                best_i, best_h = 0, -1
                for i in range(len(r) - GROW_MAX_WORD_CHARS + 1):
                    h = max((bigram_hits.get(r[j:j + 2], 0)
                             for j in range(i, i + GROW_MAX_WORD_CHARS - 1)),
                            default=0)
                    if h > best_h:
                        best_i, best_h = i, h
                word = r[best_i:best_i + GROW_MAX_WORD_CHARS]
            evidence = max((bigram_hits.get(word[i:i + 2], 0)
                            for i in range(len(word) - 1)), default=1)
            raw[word] = max(raw.get(word, 0), evidence)

    # 短词优先：长词若包含某个短词且证据不更高，丢掉长词
    counts: dict[str, int] = {}
    for word, ev in raw.items():
        if any(other != word and len(other) < len(word) and other in word
               and raw[other] >= ev for other in raw):
            continue
        counts[word] = ev
    # 兜底：内容词一个都没抽出来（纯问句）时，用"被问的事"补位——
    # 用户反复问名字 = 他在意，图里该有痕迹
    if not counts:
        counts.update(_question_objects(texts))
    return counts


def grow_from_conversation(database: Database | None = None,
                           window_seconds: int = GROW_WINDOW_SECONDS) -> dict:
    """第三段（新增）：对话驱动生长。

    命中已有节点 → 激活 +1 并更新 last_access（matched）；
    图里没有 → 长一个 concept:{词} 节点 + 与最活跃节点连 related_to 边。
    限额：每 tick 最多 GROW_MAX_PER_TICK 个新节点；总量封顶 GROW_NODE_CAP。
    """
    dbx = database or db
    conn = dbx.conn()
    texts = _recent_material(dbx, window_seconds)
    if not texts:
        return {"matched": [], "new_nodes": [], "new_edges": 0, "scanned": 0}
    from app.memory.recall import jaccard
    names = [r["name"] for r in conn.execute(
        "SELECT name FROM graph_nodes").fetchall()]
    name_set = set(names)
    total = len(names)
    cands = _candidate_concepts(texts)
    matched: list[str] = []
    new_nodes: list[str] = []
    new_edges = 0
    skipped_no_anchor = 0
    # 排序：出现消息数多优先，其次词更长（更具体）
    ranked = sorted(cands.items(), key=lambda kv: (-kv[1], -len(kv[0])))
    for word, hits in ranked:
        if hits < GROW_MIN_MESSAGES:
            continue
        best_name, best_score = None, 0.0
        for name in names:
            if word in name or name in word:
                best_name, best_score = name, 1.0
                break
            score = jaccard(word, name)
            if score > best_score:
                best_name, best_score = name, score
        if best_name and best_score >= GROW_MATCH_THRESHOLD:
            conn.execute(
                "UPDATE graph_nodes SET activation_count=activation_count+1,"
                " last_access=? WHERE name=?", (_now(), best_name))
            matched.append(best_name)
            continue
        if best_name and best_score >= GROW_LINK_THRESHOLD:
            # 已知概念的弱连接：只加强连接，不新建节点（防"上班/工作/压力"名词堆）
            conn.execute(
                "UPDATE graph_nodes SET activation_count=activation_count+1,"
                " last_access=? WHERE name=?", (_now(), best_name))
            matched.append(best_name)
            continue
        # 生长：图里没有这个概念
        if total + len(new_nodes) >= GROW_NODE_CAP:
            log_event("graph_capacity_reached", nodes=total,
                      msg=f"图容量到顶（{GROW_NODE_CAP}），停止生长")
            break
        if len(new_nodes) >= GROW_MAX_PER_TICK:
            break
        if f"concept:{word}" in name_set:
            continue
        # 生长锚点：优先"材料里真实出现的"已知概念（新词与它有语义关联）；
        # 找不到就退回最活跃节点（冷启动不至于长不出东西），但要求证据更硬
        anchor = _in_material_anchor(names, texts, dbx, exclude=f"concept:{word}")
        if anchor is None:
            if hits < GROW_MIN_MESSAGES_WITHOUT_ANCHOR:
                skipped_no_anchor += 1
                continue
            row = conn.execute(
                "SELECT name FROM graph_nodes WHERE name != ?"
                " ORDER BY activation_count DESC, id LIMIT 1",
                (f"concept:{word}",)).fetchone()
            if row is None:
                skipped_no_anchor += 1
                continue
            anchor = row["name"]
        add_node("concept", f"concept:{word}", {"auto": True}, database=dbx)
        add_edge(f"concept:{word}", anchor, "related_to",
                 GROW_EDGE_WEIGHT, database=dbx)
        conn.execute(
            "UPDATE graph_edges SET pred_error=? WHERE src=? AND dst=?",
            (GROW_EDGE_PE, f"concept:{word}", anchor))
        new_edges += 1
        new_nodes.append(f"concept:{word}")
        name_set.add(f"concept:{word}")
        names.append(f"concept:{word}")
        from app.cognition.audit import audit
        audit("graph_grow_auto", f"concept:{word}",
              f"对话驱动生长（{hits} 条消息提及，锚点 {anchor}）", database=dbx)
    conn.commit()
    return {"matched": matched, "new_nodes": new_nodes, "new_edges": new_edges,
            "scanned": len(cands), "skipped_no_anchor": skipped_no_anchor}


def _in_material_anchor(names: list[str], texts: list[str], database: Database,
                        exclude: str | None = None) -> str | None:
    """在对话材料里找真实锚点：名字（去前缀）出现在材料中的节点里，取最活跃的。

    成本：O(节点数 × 材料词数)。当前规模（≤500 节点 / 几十个词）每 tick 上万次比较，
    不构成瓶颈；图到顶时若要优化，可换成 bigram → 节点名的倒排索引。
    """
    from app.memory.recall import content_terms
    material_terms: set[str] = set()
    for t in texts:
        material_terms.update(content_terms(t, 2, 4))
    if not material_terms:
        return None
    conn = database.conn()
    best, best_act = None, -1
    for name in names:
        if name == exclude:
            continue
        core = name.split(":", 1)[-1]
        if len(core) < 2:
            continue
        hit = core in material_terms or any(
            core in t or t in core for t in material_terms)
        if not hit:
            continue
        row = conn.execute(
            "SELECT activation_count FROM graph_nodes WHERE name=?", (name,)).fetchone()
        act = int(row["activation_count"]) if row else 0
        if act > best_act:
            best, best_act = name, act
    return best


def grow_tick(elapsed_seconds: float, database: Database | None = None) -> dict:
    """活图 tick（三段）：① 边权重衰减 ② 高困惑边邻居联想 ③ 对话驱动生长。

    衰减：weight × 0.995^(分钟数)，下限 0.05（不删边，符合永不删除原则）。
    联想：pred_error > HOT_THRESHOLD 的边，其邻居 activation_count+1。
    生长：从最近对话抽概念 → 命中加激活 / 没命中长节点（限额 2/tick）。
    """
    dbx = database or db
    conn = dbx.conn()
    factor = 0.995 ** max(0.0, elapsed_seconds / 60.0)
    conn.execute(
        "UPDATE graph_edges SET weight=MAX(0.05, ROUND(weight*?, 4))", (factor,))
    # 第二段：高困惑边触发邻居联想（阈值降到 0.35，让"她一直在想的事"能触发）
    hot = conn.execute(
        "SELECT id, src, dst FROM graph_edges WHERE pred_error > ? LIMIT 2",
        (HOT_THRESHOLD,)).fetchall()
    touched = 0
    for edge in hot:
        for name in (edge["src"], edge["dst"]):
            rows = conn.execute(
                "SELECT src, dst FROM graph_edges WHERE (src=? OR dst=?) LIMIT 3",
                (name, name)).fetchall()
            for r in rows:
                other = r["dst"] if r["src"] == name else r["src"]
                conn.execute(
                    "UPDATE graph_nodes SET activation_count=activation_count+1,"
                    " last_access=? WHERE name=?", (_now(), other))
                touched += 1
    conn.commit()
    # 第三段：对话驱动生长（本 tick 新长出来的东西）
    growth = grow_from_conversation(dbx)
    if hot or growth["new_nodes"] or growth["matched"]:
        log_event("graph_growth", hot_edges=len(hot), associations=touched,
                  matched_nodes=len(growth["matched"]),
                  new_nodes=len(growth["new_nodes"]),
                  new_edges=growth["new_edges"],
                  growth=growth["new_nodes"][:5],
                  msg=(f"活图 tick：联想 {touched} 次 · 命中 {len(growth['matched'])}"
                       f" · 新节点 {len(growth['new_nodes'])}"
                       f" · 新边 {growth['new_edges']}"))
    if hot:
        log.info("活图 tick：高困惑边 %d 条触发邻居联想 %d 次", len(hot), touched)
    return {"decay_factor": round(factor, 4), "hot_edges": len(hot),
            "associations": touched,
            "matched_nodes": len(growth["matched"]),
            "new_nodes": len(growth["new_nodes"]),
            "new_edges": growth["new_edges"]}
