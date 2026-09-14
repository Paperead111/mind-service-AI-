# -*- coding: utf-8 -*-
"""实地诊断（只读）：对活库 data/mind.db 跑 查1/2/3/4/5/6。

只读连接（file:...?mode=ro）——不写、不迁移、不加列。
用法：python scripts/diag_live_checks.py > .tmp/diag_out.txt
"""
import json
import sqlite3
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "mind.db"


def q(conn, sql, args=()):
    try:
        return conn.execute(sql, args).fetchall()
    except Exception as exc:                      # 表/列不存在时也要出报告
        return [{"__error__": f"{type(exc).__name__}: {exc}"}]


def one(conn, sql, args=()):
    rows = q(conn, sql, args)
    return rows[0] if rows else None


def section(title):
    print("\n" + "=" * 68)
    print(title)
    print("=" * 68)


def main():
    if not DB.is_file():
        print(f"库不存在：{DB}")
        return
    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    print(f"库：{DB}  ｜  {DB.stat().st_size/1024:.0f} KB")

    # ---------- 查 1：图生长 ----------
    section("查 1 · 图生长")
    print("[最近 20 个节点]")
    for r in q(conn, "SELECT ts, name FROM graph_nodes ORDER BY id DESC LIMIT 20"):
        print(f"  - {dict(r)}")
    grow = one(conn, "SELECT COUNT(*) c FROM audit_log WHERE action='graph_grow_auto'")
    print(f"[audit_log graph_grow_auto 条数] {grow['c'] if grow else '?'}")
    print("[life_log graph_growth 最近 5 条 detail]")
    for r in q(conn, "SELECT ts, detail FROM life_log WHERE event='graph_growth'"
                     " ORDER BY id DESC LIMIT 5"):
        print(f"  - {dict(r)}")
    tot = one(conn, "SELECT COUNT(*) n, (SELECT COUNT(*) FROM graph_edges) e"
                    " FROM graph_nodes")
    print(f"[节点/边总数] {tot['n']} / {tot['e']}")

    # ---------- 查 2（原清单缺号）：记忆写入 ----------
    section("查 2 · 记忆写入（episodic）")
    for t in ("conversations", "episodic_memories", "semantic_memories",
              "emotional_memories"):
        r = one(conn, f"SELECT COUNT(*) c FROM {t}")
        print(f"  {t}: {r['c'] if r else '?'}")
    print("[最近 5 条 episodic（summary / importance / created_at）]")
    for r in q(conn, "SELECT summary, importance, created_at FROM episodic_memories"
                     " ORDER BY id DESC LIMIT 5"):
        print(f"  - {dict(r)}")

    # ---------- 查 3：静默规划 ----------
    section("查 3 · 静默规划")
    for r in q(conn, "SELECT ts, detail FROM life_log WHERE event='silent_planning'"
                     " ORDER BY id DESC LIMIT 5"):
        print(f"  - {dict(r)}")
    print("[life_log 事件直方图（最近 500 行）]")
    for r in q(conn, "SELECT event, COUNT(*) c FROM (SELECT event FROM life_log"
                     " ORDER BY id DESC LIMIT 500) GROUP BY event ORDER BY c DESC"):
        print(f"  {r['event']}: {r['c']}")

    # ---------- 查 4：主动系统 ----------
    section("查 4 · 主动系统")
    for t, extra in (("shadow_log", ""), ("proactive_sent", ""),
                     ("proactive_deferred", " WHERE resolved=0")):
        r = one(conn, f"SELECT COUNT(*) c FROM {t}{extra}")
        print(f"  {t}{extra}: {r['c'] if r else '?'}")
    hb = one(conn, "SELECT COUNT(*) c FROM life_log WHERE event IN"
                   " ('heartbeat','proactive_blocked','interjection')")
    print(f"  life_log heartbeat/proactive_blocked/interjection: {hb['c'] if hb else '?'}")
    print("[主动设置]")
    for r in q(conn, "SELECT key, value FROM system_settings WHERE key IN"
                     " ('proactive_enabled','shadow_mode','proactive_daily_budget',"
                     "'last_user_message_at','conversation_grace_seconds',"
                     "'last_interjection_at','unread_notify','incubation_pending')"):
        print(f"  {r['key']} = {r['value']!r}")
    print("[最近 3 条 shadow_log / proactive_sent]")
    for r in q(conn, "SELECT trigger_type, ts, substr(planned_message,1,40) m"
                     " FROM shadow_log ORDER BY id DESC LIMIT 3"):
        print(f"  shadow: {dict(r)}")
    for r in q(conn, "SELECT trigger_type, ts, substr(message,1,40) m"
                     " FROM proactive_sent ORDER BY id DESC LIMIT 3"):
        print(f"  sent:   {dict(r)}")

    # ---------- 查 5：RPE ----------
    section("查 5 · RPE（drive_state）")
    r = one(conn, "SELECT * FROM drive_state WHERE id=1")
    print(f"  {dict(r) if r else '（无行）'}")

    # ---------- 查 6：工作记忆 ----------
    section("查 6 · 工作记忆")
    rows = q(conn, "SELECT * FROM working_memory ORDER BY slot")
    if not rows:
        print("  （空）")
    for r in rows:
        print(f"  - {dict(r)}")

    # ---------- 附：上下文读数 ----------
    section("附 · 其他上下文")
    r = one(conn, "SELECT COUNT(*) n, SUM(pe='') FROM graph_edges")
    print(f"[graph_edges] {dict(r) if r else '?'}")
    for r in q(conn, "SELECT src, dst, pred_error, weight FROM graph_edges"
                     " ORDER BY pred_error DESC LIMIT 5"):
        print(f"  - {dict(r)}")
    print("[goals]")
    for r in q(conn, "SELECT id, content, priority, progress, status, last_progress_at"
                     " FROM goals"):
        print(f"  - {dict(r)}")
    print("[conversations 最近 5 条]")
    for r in q(conn, "SELECT id, role, substr(content,1,30) c, emotion, ts"
                     " FROM conversations ORDER BY id DESC LIMIT 5"):
        print(f"  - {dict(r)}")
    print("[thoughts 最近 3 条]")
    for r in q(conn, "SELECT id, substr(content,1,40) c, source, surfaced, created_at"
                     " FROM thoughts ORDER BY id DESC LIMIT 3"):
        print(f"  - {dict(r)}")
    for k in ("latent_intentions", "discourse_trail", "subjective_state",
              "last_health_check_date", "pending_agenda"):
        r = one(conn, "SELECT value FROM system_settings WHERE key=?", (k,))
        v = (r["value"] if r else None) or ""
        print(f"[{k}] {v[:300]}")
    print("[emotion_state]")
    r = one(conn, "SELECT * FROM emotion_state WHERE id=1")
    if r:
        d = dict(r)
        print("  " + json.dumps({k: d[k] for k in (
            "valence", "arousal", "dominant", "user_perceived_valence",
            "user_perceived_arousal") if k in d}, ensure_ascii=False))
        rel = {k: d.get(k) for k in ("attachment", "security", "vulnerability",
                                     "defense_activation") if k in d}
        print("  关系状态量：" + (json.dumps(rel, ensure_ascii=False) if rel
                                 else "（库里还没有这 4 列——服务未用新代码启动过）"))
    conn.close()


if __name__ == "__main__":
    main()
