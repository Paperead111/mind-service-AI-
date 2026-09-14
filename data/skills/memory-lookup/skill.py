"""记忆检索技能：真正的工具函数（function calling）。"""

from app.db import db
from app.memory.recall import recall


def memory_recall(args, database=None):
    """检索记忆库。"""
    query = str((args or {}).get("query", ""))
    if not query:
        return "（没有提供检索词）"
    hits = recall(query, k=5, database=database or db)
    if not hits:
        return "（没有检索到相关记忆）"
    return "\n".join(f"- [{h['kind']}] {h['content']}" for h in hits)


def run(db, user_text):  # 兼容旧触发路径
    return memory_recall({"query": user_text}, database=db)
