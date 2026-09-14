"""记忆库修复验收：普通对话写入 episodic（recall 才能查到"想起"）。

背景（asdf.md 一）：conversations 每轮都写，但 recall() 只查
episodic/semantic，普通对话两个入口都不写 → 检索永远空、主动来源证明必失败。

运行：python -m pytest tests/test_memory_turn.py -q
"""
import unittest
from pathlib import Path

from app.db import Database
from app.memory.recall import recall
from app.memory.store import MemoryStore

TEST_DB = Path(r"D:\DeepSeek Harness\mind-service\.tmp\test_memory_turn.db")


class MemoryTurnCase(unittest.TestCase):
    def setUp(self):
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(TEST_DB) + suffix)
            if p.exists():
                p.unlink()
        self.db = Database(TEST_DB)
        self.store = MemoryStore(self.db)

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(TEST_DB) + suffix)
            if p.exists():
                p.unlink()


class TestRememberTurn(MemoryTurnCase):
    def test_turn_written_to_episodic(self):
        mem_id = self.store.remember_turn(
            "我下周三要去杭州出差", "杭州啊，那几天降温，记得带外套。",
            topic="杭州", emotion="喜悦", intensity=40)
        self.assertIsNotNone(mem_id)
        row = self.db.conn().execute(
            "SELECT * FROM episodic_memories WHERE id=?", (mem_id,)).fetchone()
        self.assertIn("杭州出差", row["summary"])
        self.assertIn("杭州", row["tags"])
        self.assertIn("喜悦", row["tags"])
        self.assertEqual(row["importance"], 0.5)

    def test_degraded_turn_not_written(self):
        self.assertIsNone(self.store.remember_turn(
            "在吗", "（信号中断）", is_degraded=1))
        count = self.db.conn().execute(
            "SELECT COUNT(*) c FROM episodic_memories").fetchone()["c"]
        self.assertEqual(count, 0)

    def test_duplicate_within_60s_not_written(self):
        self.store.remember_turn("同一句话", "第一次回复")
        self.assertIsNone(self.store.remember_turn("同一句话", "重生成后的回复"))
        count = self.db.conn().execute(
            "SELECT COUNT(*) c FROM episodic_memories").fetchone()["c"]
        self.assertEqual(count, 1)

    def test_importance_by_depth(self):
        self.store.remember_turn("嗯", "嗯。")                      # 碎片
        long_text = ("我最近一直在想换工作的事情，投出去的几份简历到现在都还没有回音，"
                     "心里有点慌，晚上也睡不好觉")
        self.store.remember_turn(long_text, "投了几家？", intensity=30)   # 长句深轮
        rows = self.db.conn().execute(
            "SELECT importance FROM episodic_memories ORDER BY id").fetchall()
        self.assertEqual(rows[0]["importance"], 0.35)
        self.assertEqual(rows[1]["importance"], 0.75)

    def test_flashbulb_intensity_marks_deep(self):
        self.store.remember_turn("我很难过", "我在。", intensity=85)
        row = self.db.conn().execute(
            "SELECT importance FROM episodic_memories ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(row["importance"], 0.75)


class TestRecallSeesDialogue(MemoryTurnCase):
    def test_recall_returns_episodic_turn(self):
        """修复的核心验收：普通对话能被 recall 想起来。"""
        self.store.remember_turn(
            "我下周三要去杭州出差", "杭州那几天降温，记得带外套。",
            topic="杭州", emotion=None, intensity=30)
        hits = recall("我下周要去杭州出差，那边天气怎么样", k=5, database=self.db)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["kind"], "episodic")
        self.assertIn("杭州", hits[0]["content"])

    def test_recall_empty_before_fix_path(self):
        """只写 conversations、不写 episodic → recall 仍为空（回归哨兵）。"""
        self.store.log_conversation("user", "我们聊过杭州的天气")
        self.store.log_conversation("assistant", "嗯，那天挺冷的。")
        self.assertEqual(recall("杭州天气", database=self.db), [])

    def test_recall_scan_limit_present(self):
        from app.memory.recall import RECALL_SCAN_LIMIT
        self.assertGreaterEqual(RECALL_SCAN_LIMIT, 100)


if __name__ == "__main__":
    unittest.main()
