# -*- coding: utf-8 -*-
"""知识库检索辅助：为 know-yourself 系列与 ash 架构技能提供按需查档。

按主题 bigram-Jaccard 排序技能目录下的知识库，返回最相关的若干章节。
零 LLM、纯文件读取；没搜到就返回如实说明。

知识库两种形态：
- 知识库/ 目录（多文件）
- 知识库.md 单文件（各节以「# 标题」分隔——精简发布形态，GitHub 上传友好）
"""
import re
from pathlib import Path

MAX_FILES = 2
MAX_CHARS = 2600   # 每份返回的上限（她的提示词容量有限）


def _tokens(text: str) -> set:
    t = re.sub(r"[\s，。！？、；：""''（）()…—-]+", "", text or "")
    grams = {t[i:i + 2] for i in range(len(t) - 1)}
    grams.update(t)
    return grams


def _jaccard(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


class _BundleChunk:
    """知识库单文件分片（鸭子类型：只暴露 read_text 与 stem，兼容打分逻辑）。"""

    def __init__(self, stem: str, content: str):
        self.stem = stem
        self._content = content

    def read_text(self, encoding="utf-8", errors="replace") -> str:
        return self._content


def _split_bundle(bundle: Path) -> list:
    """把 知识库.md 按「# 标题」切成逻辑分片。"""
    text = bundle.read_text(encoding="utf-8", errors="replace")
    chunks: list = []
    current_title, current = "", []
    for line in text.splitlines():
        if line.startswith("# ") and not line.startswith("## "):
            if current_title or current:
                chunks.append(_BundleChunk(current_title or "总览", "\n".join(current)))
            current_title, current = line[2:].strip(), []
        else:
            current.append(line)
    if current_title or current:
        chunks.append(_BundleChunk(current_title or "总览", "\n".join(current)))
    return chunks


def knowledge_lookup(skill_py_path: str, topic: str) -> str:
    """从技能目录的知识库检索。skill_py_path = 该技能 skill.py 的路径。"""
    base = Path(skill_py_path).parent
    kb = base / "知识库"
    files = sorted(kb.glob("*.md")) if kb.is_dir() else []
    if not files:
        bundle = base / "知识库.md"
        if bundle.is_file():
            files = _split_bundle(bundle)
    if not files:
        return "（该技能没有附带知识库）"
    query = (topic or "").strip()
    if not query:
        names = "、".join(f.stem[:20] for f in files[:8])
        return f"（知识库共 {len(files)} 份：{names}…——请给出具体主题）"
    scored = []
    for f in files:
        head = f.read_text(encoding="utf-8", errors="replace")[:600]
        score = 0.6 * _jaccard(query, f.stem) + 0.4 * _jaccard(query, head)
        scored.append((score, f))
    scored.sort(key=lambda x: -x[0])
    out = []
    for score, f in scored[:MAX_FILES]:
        content = f.read_text(encoding="utf-8", errors="replace")
        out.append(f"# {f.stem}\n{content[:MAX_CHARS]}")
        if len(content) > MAX_CHARS:
            out[-1] += "\n…（截断，可换主题词检索后半部分）"
    if scored and scored[0][0] <= 0.0:
        return "（知识库里没有明显匹配的内容，如实说明即可）"
    return "\n\n".join(out)
