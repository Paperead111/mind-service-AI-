# -*- coding: utf-8 -*-
"""实地诊断 part2：life.log（JSONL 事件流）里的 silent_planning / heartbeat /
graph_growth / interjection / hook 等事件——这些不在 life_log 表里。"""
import json
import sys
from collections import Counter
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / "data" / "logs" / "life.log"
WANT = ("silent_planning", "graph_growth", "heartbeat", "interjection",
        "proactive_blocked", "hook", "memory_turn", "daily_health",
        "rolling_summary", "learning_scan", "g_breakdown", "pe_accumulate",
        "pe_reduce", "cohesion_fix", "fidelity", "chat_done", "tool_permission")


def main():
    if not LOG.is_file():
        print(f"日志不存在：{LOG}")
        return
    size = LOG.stat().st_size
    print(f"life.log：{LOG}  ｜  {size/1024/1024:.2f} MB")
    counter = Counter()
    last: dict[str, list] = {k: [] for k in WANT}
    total = 0
    with LOG.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            total += 1
            ev = obj.get("event") or obj.get("fields", {}).get("event") or "?"
            counter[ev] += 1
            if ev in last:
                last[ev].append(obj)
                if len(last[ev]) > 6:          # 只留最新 6 条
                    last[ev].pop(0)
    print(f"可解析事件总数：{total}")
    print("\n[事件计数（全部）]")
    for ev, c in counter.most_common(40):
        print(f"  {ev}: {c}")

    for ev in ("silent_planning", "graph_growth", "heartbeat", "interjection",
               "g_breakdown", "cohesion_fix", "memory_turn", "daily_health"):
        print(f"\n[最近 6 条 {ev}]")
        for obj in last[ev]:
            fields = obj.get("fields", obj)
            keep = {k: v for k, v in fields.items()
                    if k in ("tick", "msg", "new_nodes", "new_edges", "matched_nodes",
                             "hot_edges", "associations", "action", "topic", "mode",
                             "chars", "skipped", "sent", "shadowed", "edge", "G",
                             "cognitive", "metabolic", "ts")}
            print(f"  - {json.dumps(keep, ensure_ascii=False)[:260]}")
        if not last[ev]:
            print("  （无）")


if __name__ == "__main__":
    main()
