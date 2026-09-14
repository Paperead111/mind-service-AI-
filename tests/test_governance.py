"""人格锚点治理测试：指纹基线 / 变更检测 / 审计与告知安排 / 文件分界。

运行：python -m pytest tests/test_governance.py -q
"""
import unittest
from pathlib import Path

from app.config import PERSONA_DIR
from app.db import Database
from app.persona.governance import check_identity_governance, identity_fingerprint

TEST_DB = Path(r"D:\DeepSeek Harness\mind-service\.tmp\test_governance.db")


class GovernanceCase(unittest.TestCase):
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

    def test_fingerprint_stable(self):
        self.assertEqual(identity_fingerprint(), identity_fingerprint())
        self.assertEqual(len(identity_fingerprint()), 64)

    def test_baseline_then_change_detected(self):
        # 首次 = 登记基线，不告警
        r1 = check_identity_governance(self.db, fingerprint="a" * 64)
        self.assertTrue(r1["baseline"])
        self.assertFalse(r1["changed"])
        # 指纹一致 = 无事
        r2 = check_identity_governance(self.db, fingerprint="a" * 64)
        self.assertFalse(r2["changed"])
        self.assertFalse(r2.get("baseline"))
        # 指纹变化 = 审计 + 告知安排
        r3 = check_identity_governance(self.db, fingerprint="b" * 64)
        self.assertTrue(r3["changed"])
        row = self.db.conn().execute(
            "SELECT * FROM audit_log WHERE action='persona_identity_changed'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row)
        self.assertIn("identity.md", row["target"])
        from app.proactive.settings import get_setting
        alert = get_setting("persona_change_alert", self.db)
        self.assertIsNotNone(alert)
        self.assertIn("b" * 12, alert)

    def test_identity_md_llm_only(self):
        """identity.md 只剩 6 条坐标：无治理话，三处矛盾已对齐。"""
        text = (PERSONA_DIR / "default" / "identity.md").read_text(encoding="utf-8")
        self.assertNotIn("修改灵魂", text)          # 治理话已拆到代码层
        self.assertNotIn("告知用户", text)
        self.assertIn("经用户确认后固定", text)      # 矛盾 1 修正
        self.assertIn("不额外表演", text)            # 矛盾 2 修正
        self.assertIn("不由对话临时塑造", text)      # 矛盾 3 修正（机制化措辞）
        self.assertNotIn("这是我想做的吗", text)     # 旧"意志"模糊写法已删

    def test_governance_doc_not_llm_facing(self):
        """GOVERNANCE.md 是开发者文档：载入器不会把它装进人格。"""
        from app.persona.loader import load_persona
        p = load_persona("default")
        self.assertNotIn("模拟意志", p.identity)
        self.assertNotIn("GOVERNANCE", p.identity)


if __name__ == "__main__":
    unittest.main()
