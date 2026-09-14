"""认知网络生长验收（asdf.md 三）：grow_tick 从衰减器改为生长+衰减器。

运行：python -m pytest tests/test_graph_growth.py -q
"""
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.cognition.network import (GROW_MAX_PER_TICK, GROW_NODE_CAP, add_edge,
                                   add_node, grow_from_conversation, grow_tick,
                                   stats)
from app.db import Database
from app.decisions.simulate import accumulate_pred_error, reduce_pred_error

TEST_DB = Path(r"D:\DeepSeek Harness\mind-service\.tmp\test_graph_growth.db")


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class GrowthCase(unittest.TestCase):
    def setUp(self):
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(TEST_DB) + suffix)
            if p.exists():
                p.unlink()
        self.db = Database(TEST_DB)

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(TEST_DB) + suffix)
            if p.exists():
                p.unlink()

    def _say(self, text: str, role: str = "user", ago: int = 30):
        self.db.conn().execute(
            "INSERT INTO conversations (session_id, role, content, is_degraded, ts)"
            " VALUES ('local', ?, ?, 0, ?)",
            (role, text, (datetime.now(timezone.utc).astimezone()
                          - timedelta(seconds=ago)).isoformat(timespec="seconds")))
        self.db.conn().commit()

    def _nodes(self) -> int:
        return self.db.conn().execute(
            "SELECT COUNT(*) c FROM graph_nodes").fetchone()["c"]


class TestConversationGrowth(GrowthCase):
    def test_new_concept_grows_node_and_edge(self):
        # 无真实锚点时要求 ≥3 条消息（质量闸：防偶发名词堆）
        self._say("我们聊聊紫罗兰这个花的养法")
        self._say("紫罗兰这个花是不是很难养")
        self._say("紫罗兰我打算下周去买一盆")
        out = grow_from_conversation(self.db)
        self.assertTrue(out["new_nodes"], out)
        names = [r["name"] for r in self.db.conn().execute(
            "SELECT name FROM graph_nodes").fetchall()]
        self.assertTrue(any("紫罗兰" in n for n in names))
        self.assertGreaterEqual(out["new_edges"], 1)
        audit_row = self.db.conn().execute(
            "SELECT * FROM audit_log WHERE action='graph_grow_auto'").fetchone()
        self.assertIsNotNone(audit_row)

    def test_repeated_concept_matches_existing_node(self):
        add_node("concept", "concept:搬家", database=self.db)
        for i in range(2):
            self._say(f"搬家的事情我又想了想第{i}遍")
        out = grow_from_conversation(self.db)
        self.assertIn("concept:搬家", out["matched"])
        self.assertFalse(any("搬家" in n for n in out["new_nodes"]))
        act = self.db.conn().execute(
            "SELECT activation_count FROM graph_nodes WHERE name='concept:搬家'"
        ).fetchone()["activation_count"]
        self.assertGreaterEqual(act, 1)

    def test_single_mention_does_not_grow(self):
        self._say("今天看到一个叫弗拉基米尔的画家")
        out = grow_from_conversation(self.db)
        self.assertFalse(any("弗拉基米尔" in n for n in out["new_nodes"]))

    def test_limit_two_nodes_per_tick(self):
        for w in ("波斯菊", "蓝雪花", "尤加利"):
            self._say(f"{w}这个植物我也养过一盆")
            self._say(f"{w}后来又枯了，挺可惜")
        out = grow_from_conversation(self.db)
        self.assertLessEqual(len(out["new_nodes"]), GROW_MAX_PER_TICK)

    def test_capacity_cap_stops_growth(self):
        base = self._nodes()                          # 种子节点（自我/存在）
        for i in range(GROW_NODE_CAP):
            self.db.conn().execute(
                "INSERT INTO graph_nodes (ntype, name, meta, created_at)"
                " VALUES ('concept', ?, '{}', ?)", (f"fill:{i}", _now()))
        self.db.conn().commit()
        self._say("风信子这个花我也想过要种")
        self._say("风信子据说味道很冲")
        out = grow_from_conversation(self.db)
        self.assertEqual(out["new_nodes"], [])      # 到顶不再长
        self.assertEqual(self._nodes(), base + GROW_NODE_CAP)


class TestGrowTick(GrowthCase):
    def test_tick_reports_all_three_segments(self):
        add_node("concept", "concept:工作", database=self.db)
        add_node("concept", "concept:压力", database=self.db)
        add_edge("concept:工作", "concept:压力", "related_to", 1.0, database=self.db)
        self.db.conn().execute(
            "UPDATE graph_edges SET pred_error=0.4 WHERE src='concept:工作'")
        self.db.conn().commit()
        self._say("工作上的压力最近有点大")
        self._say("工作压力这事我想不明白")
        out = grow_tick(60.0, self.db)
        self.assertIn("decay_factor", out)
        self.assertIn("associations", out)
        self.assertIn("new_nodes", out)
        self.assertIn("new_edges", out)
        self.assertEqual(out["hot_edges"], 1)       # 0.4 > 0.35 阈值生效

    def test_edge_weight_decays_not_increases(self):
        add_node("concept", "a", database=self.db)
        add_node("concept", "b", database=self.db)
        add_edge("a", "b", "related_to", 1.0, database=self.db)
        grow_tick(600.0, self.db)
        w = self.db.conn().execute(
            "SELECT weight FROM graph_edges").fetchone()["weight"]
        self.assertLess(w, 1.0)
        self.assertGreaterEqual(w, 0.05)

    def test_stats_growth_rate_visible(self):
        self._say("我们聊聊向日葵")
        self._say("向日葵这个花好养吗")
        self._say("向日葵我明年想种一片")
        grow_from_conversation(self.db)
        s = stats(self.db)
        self.assertIn("growth_rate_1h", s)
        self.assertGreaterEqual(s["growth_rate_1h"]["nodes"], 1)


class TestPerEdgePredError(GrowthCase):
    def test_topic_matched_edge_only(self):
        add_node("concept", "concept:数学", database=self.db)
        add_node("concept", "concept:物理", database=self.db)
        add_node("concept", "concept:门槛", database=self.db)
        add_node("concept", "concept:实验", database=self.db)
        add_edge("concept:数学", "concept:门槛", "related_to", 1.0, database=self.db)
        add_edge("concept:物理", "concept:实验", "related_to", 1.0, database=self.db)
        self.db.conn().execute("UPDATE graph_edges SET pred_error=0.2")
        self.db.conn().commit()
        accumulate_pred_error(self.db, topic="数学门槛太高了")
        rows = {r["src"]: r["pred_error"] for r in self.db.conn().execute(
            "SELECT src, pred_error FROM graph_edges WHERE src LIKE 'concept:%'"
        ).fetchall()}
        self.assertGreater(rows["concept:数学"], 0.2)     # 命中的边涨
        self.assertEqual(rows["concept:物理"], 0.2)       # 无关的边不动

    def test_reduce_topic_matched_edge(self):
        add_node("concept", "concept:考研", database=self.db)
        add_node("concept", "concept:规划", database=self.db)
        add_edge("concept:考研", "concept:规划", "related_to", 1.0, database=self.db)
        self.db.conn().execute(
            "UPDATE graph_edges SET pred_error=0.5 WHERE src='concept:考研'")
        self.db.conn().commit()
        reduce_pred_error("REPLY", self.db, topic="考研规划怎么做")
        pe = self.db.conn().execute(
            "SELECT pred_error FROM graph_edges WHERE src='concept:考研'"
        ).fetchone()["pred_error"]
        self.assertLess(pe, 0.5)

    def test_no_topic_falls_back_to_top_edge(self):
        add_node("concept", "x", database=self.db)
        add_node("concept", "y", database=self.db)
        add_edge("x", "y", "related_to", 1.0, database=self.db)
        self.db.conn().execute("UPDATE graph_edges SET pred_error=0.1")
        self.db.conn().commit()
        accumulate_pred_error(self.db)                    # 无话题 → 回退最高边
        pe = self.db.conn().execute(
            "SELECT pred_error FROM graph_edges").fetchone()["pred_error"]
        self.assertGreater(pe, 0.1)


if __name__ == "__main__":
    unittest.main()
