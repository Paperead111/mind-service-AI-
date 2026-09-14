"""对话中插话验收（asdf.md 二）：插话分支 4 规则 + 消费才清空。

运行：python -m pytest tests/test_interjection.py -q
"""
import asyncio
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.db import Database
from app.proactive.engine import HeartbeatEngine
from app.proactive.settings import get_setting, set_setting

TZ = ZoneInfo("Asia/Shanghai")
TEST_DB = Path(r"D:\DeepSeek Harness\mind-service\.tmp\test_interjection.db")


async def fake_compose(messages):
    return "对了，我想起一件事——上次你说的那个方案，我又琢磨了一下。"


class InterjectionCase(unittest.TestCase):
    def setUp(self):
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(TEST_DB) + suffix)
            if p.exists():
                p.unlink()
        self.db = Database(TEST_DB)
        self.engine = HeartbeatEngine(self.db, None, None)
        self.now = datetime.now(TZ).replace(hour=15, minute=0, second=0, microsecond=0)

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(TEST_DB) + suffix)
            if p.exists():
                p.unlink()

    # ---------- 造场景 ----------

    def _conversation(self, last_role="assistant", last_age_seconds=120,
                      user_age_seconds=240):
        conn = self.db.conn()
        conn.execute(
            "INSERT INTO conversations (role, content, ts) VALUES ('user', ?, ?)",
            ("你觉得我该不该换工作", (self.now - timedelta(seconds=user_age_seconds))
             .isoformat(timespec="seconds")))
        conn.execute(
            "INSERT INTO conversations (role, content, ts) VALUES ('assistant', ?, ?)",
            ("先别急着定，你想清楚最在意什么了吗",
             (self.now - timedelta(seconds=last_age_seconds))
             .isoformat(timespec="seconds")))
        if last_role == "user":
            conn.execute(
                "INSERT INTO conversations (role, content, ts) VALUES ('user', ?, ?)",
                ("嗯，我再想想", (self.now - timedelta(seconds=30))
                 .isoformat(timespec="seconds")))
        conn.commit()
        set_setting("last_user_message_at",
                    (self.now - timedelta(seconds=user_age_seconds))
                    .isoformat(timespec="seconds"), self.db)

    def _thought(self, content="我在想她说的换工作这件事，其实还有一层没说"):
        conn = self.db.conn()
        cur = conn.execute(
            "INSERT INTO thoughts (content, source, surfaced, created_at)"
            " VALUES (?,?,0,?)",
            (content, "flow", self.now.isoformat(timespec="seconds")))
        conn.commit()
        return cur.lastrowid

    def _run(self):
        return asyncio.run(self.engine.run(now=self.now, compose=fake_compose))


class TestInterjectionRules(InterjectionCase):
    def test_interjects_when_all_rules_pass(self):
        self._conversation()
        tid = self._thought()
        out = self._run()
        self.assertEqual(out.get("interjected"), 1)
        self.assertEqual(out["shadowed"], 1)          # 默认影子模式
        row = self.db.conn().execute(
            "SELECT * FROM shadow_log WHERE trigger_type='interjection'").fetchone()
        self.assertIsNotNone(row)
        # 消费：插话时刻已记录 + 念头标记已浮出
        self.assertTrue(get_setting("last_interjection_at", self.db))
        surfaced = self.db.conn().execute(
            "SELECT surfaced FROM thoughts WHERE id=?", (tid,)).fetchone()["surfaced"]
        self.assertEqual(surfaced, 1)

    def test_no_interjection_when_user_just_spoke(self):
        self._conversation(user_age_seconds=30)       # 用户刚说完 → 不抢话
        self._thought()
        out = self._run()
        self.assertEqual(out.get("interjected"), 0)
        self.assertIn("不抢话", out["skipped"])

    def test_gap_and_turns_are_or_conditions(self):
        """频率门槛是 OR：时间够（40 分钟）就够了，不必凑满 5 轮。"""
        self._conversation()
        self._thought()
        set_setting("last_interjection_at",
                    (self.now - timedelta(minutes=40)).isoformat(timespec="seconds"),
                    self.db)
        out = self._run()
        self.assertEqual(out.get("interjected"), 1)

    def test_blocked_when_neither_time_nor_turns(self):
        """既没到时间、也没聊够 → 不插话。"""
        self._conversation()
        self._thought()
        set_setting("last_interjection_at",
                    (self.now - timedelta(minutes=5)).isoformat(timespec="seconds"),
                    self.db)
        out = self._run()
        self.assertEqual(out.get("interjected"), 0)
        self.assertIn("时间没到", out["skipped"])

    def test_no_interjection_when_last_turn_is_user(self):
        self._conversation(last_role="user")
        self._thought()
        out = self._run()
        self.assertEqual(out.get("interjected"), 0)
        self.assertIn("最后一轮不是她的回复", out["skipped"])

    def test_no_interjection_inside_window(self):
        self._conversation(last_age_seconds=20)       # 她刚回复完
        self._thought()
        out = self._run()
        self.assertEqual(out.get("interjected"), 0)
        self.assertIn("留一点静默", out["skipped"])

    def test_no_source_no_interjection(self):
        self._conversation()                          # 没有念头 / latent / 高困惑边
        out = self._run()
        self.assertEqual(out.get("interjected"), 0)
        self.assertIn("内容源为空", out["skipped"])

    def test_disabled_switch(self):
        from app.config import settings
        self._conversation()
        self._thought()
        old = settings.interjection_enabled
        settings.interjection_enabled = False
        try:
            out = self._run()
            self.assertEqual(out.get("interjected"), 0)
            self.assertIn("插话分支已关闭", out["skipped"])
        finally:
            settings.interjection_enabled = old


class TestConsumeOnlyOnDelivery(InterjectionCase):
    def test_notify_kept_until_delivered(self):
        """孵化信号：候选生成后不立即清空（消费才清空）。"""
        set_setting("unread_notify", str(int(self.now.timestamp())), self.db)
        # 用户不在对话中（grace 之外）→ 走 9 步链；但无来源 → 候选被丢弃
        set_setting("last_user_message_at",
                    (self.now - timedelta(hours=3)).isoformat(timespec="seconds"),
                    self.db)
        self.db.conn().execute(
            "INSERT INTO conversations (role, content, ts) VALUES ('user', ?, ?)",
            ("在吗", (self.now - timedelta(hours=3)).isoformat(timespec="seconds")))
        self.db.conn().commit()
        out = self._run()
        self.assertIsNotNone(get_setting("unread_notify", self.db))  # 仍保留
        self.assertTrue(get_setting("incubation_pending", self.db))
        self.assertGreaterEqual(out["dropped_no_source"] + out["deferred"], 0)

    def test_expired_notify_cleared(self):
        """6 小时前的孵化信号过期 → 清掉，不再产生候选。"""
        old_ts = int((self.now - timedelta(hours=7)).timestamp())
        set_setting("unread_notify", str(old_ts), self.db)
        set_setting("last_user_message_at",
                    (self.now - timedelta(hours=3)).isoformat(timespec="seconds"),
                    self.db)
        self._run()
        self.assertIn(get_setting("unread_notify", self.db), ("", None))


if __name__ == "__main__":
    unittest.main()
