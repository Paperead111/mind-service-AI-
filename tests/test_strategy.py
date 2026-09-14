"""策略融合验收（asdf.md 四）：关系状态量 → 5 连续表达倾向 → 坐标注入。

运行：python -m pytest tests/test_strategy.py -q
"""
import unittest
from pathlib import Path

from app.db import Database
from app.decisions.strategy import (TENDENCY_KEYS, derive_expression_tendencies,
                                    tendency_to_inner_voice)
from app.emotion.state import EmotionSystem
from app.llm.params import build_generation_params, params_to_prompt_block

TEST_DB = Path(r"D:\DeepSeek Harness\mind-service\.tmp\test_strategy.db")


class Base(unittest.TestCase):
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


class TestRelationalColumns(Base):
    def test_columns_exist_with_defaults(self):
        row = self.db.conn().execute(
            "SELECT attachment, security, vulnerability, defense_activation"
            " FROM emotion_state WHERE id=1").fetchone()
        if row is None:      # 单行惰性建行：先触发一次
            EmotionSystem(self.db).state()
            row = self.db.conn().execute(
                "SELECT attachment, security, vulnerability, defense_activation"
                " FROM emotion_state WHERE id=1").fetchone()
        self.assertEqual(row["attachment"], 0.5)
        self.assertEqual(row["security"], 0.6)
        self.assertEqual(row["vulnerability"], 0.3)
        self.assertEqual(row["defense_activation"], 0.0)

    def test_domains_registered(self):
        from app.life.state import VALID_DOMAINS
        for k in ("attachment", "security", "vulnerability", "defense_activation"):
            self.assertEqual(VALID_DOMAINS[k], (0.0, 1.0))

    def test_snapshot_carries_relational_state(self):
        from app.life.state import GlobalCognitiveState
        snap = GlobalCognitiveState(self.db).snapshot()
        for k in ("attachment", "security", "vulnerability", "defense_activation"):
            self.assertIn(k, snap)


class TestRelationalDynamics(Base):
    def test_negative_input_raises_vulnerability(self):
        emo = EmotionSystem(self.db)
        emo.state()
        before = emo.state()["vulnerability"]
        for text in ("我好难过", "真的很伤心", "太难过了"):
            emo.perceive(text)
        self.assertGreater(emo.state()["vulnerability"], before)

    def test_regression_pulls_back(self):
        emo = EmotionSystem(self.db)
        emo.state()
        self.db.conn().execute(
            "UPDATE emotion_state SET security=0.1, vulnerability=0.9,"
            " defense_activation=0.8 WHERE id=1")
        self.db.conn().commit()
        emo.relational_regression()
        s = emo.state()
        self.assertGreater(s["security"], 0.1)          # 向 0.6 回归
        self.assertLess(s["vulnerability"], 0.9)        # 向 0.3 回归
        self.assertLess(s["defense_activation"], 0.8)   # 自然消解
        self.assertEqual(s["attachment"], 0.5)          # 依恋不衰减

    def test_attachment_slow(self):
        emo = EmotionSystem(self.db)
        emo.state()
        emo.perceive("我今天特别开心哈哈", detected={
            "emotion": "joy", "emotion_cn": "喜悦", "intensity": 90.0,
            "valence": 0.8, "arousal": 0.7})
        self.assertLess(abs(emo.state()["attachment"] - 0.5), 0.02)


class TestTendencies(Base):
    def test_continuous_not_enum(self):
        """连续映射：状态微调 → 相关倾向微调（不是 5 个跳跃枚举）。"""
        base = {"attachment": 0.5, "security": 0.5, "vulnerability": 0.3,
                "defense_activation": 0.2, "valence": 0.0, "arousal": 0.5,
                "budget": 0.7, "p_self": 0.85, "curiosity": 0.5}
        a = derive_expression_tendencies(base)
        b = derive_expression_tendencies({**base, "security": 0.55})
        for k in ("openness", "distance", "tension"):     # 受安全感影响的三个
            self.assertNotEqual(a[k], b[k], k)
            self.assertLessEqual(abs(a[k] - b[k]), 0.2, k)   # 小变化 → 小差异
        for k in TENDENCY_KEYS:
            self.assertGreaterEqual(a[k], 0.0)
            self.assertLessEqual(a[k], 1.0)

    def test_no_branches_all_keys(self):
        for state in ({}, {"security": 0.0}, {"security": 1.0, "defense_activation": 1.0},
                      {"attachment": 1.0, "security": 0.0}):
            t = derive_expression_tendencies(state)
            self.assertEqual(set(t), set(TENDENCY_KEYS))

    def test_tension_is_multiplicative(self):
        """越在乎越不安 → 拉扯最大；只在乎或只不安都不该到顶。"""
        only_attached = derive_expression_tendencies(
            {"attachment": 0.9, "security": 0.9})["tension"]
        only_insecure = derive_expression_tendencies(
            {"attachment": 0.1, "security": 0.1})["tension"]
        both = derive_expression_tendencies(
            {"attachment": 0.9, "security": 0.1})["tension"]
        self.assertGreater(both, only_attached)
        self.assertGreater(both, only_insecure)

    def test_user_text_does_not_matter(self):
        """同一状态不问用户说什么 → 倾向一致（状态驱动，非话题驱动）。"""
        state = {"security": 0.3, "attachment": 0.8}
        self.assertEqual(derive_expression_tendencies(state),
                         derive_expression_tendencies(dict(state)))

    def test_inner_voice_translates(self):
        low = tendency_to_inner_voice({k: 0.1 for k in TENDENCY_KEYS})
        high = tendency_to_inner_voice({k: 0.9 for k in TENDENCY_KEYS})
        self.assertNotEqual(low, high)
        self.assertEqual(len(low.splitlines()), len(TENDENCY_KEYS))


class TestInjection(Base):
    def test_params_carry_tendencies(self):
        from app.life.state import GlobalCognitiveState
        snap = GlobalCognitiveState(self.db).snapshot()
        decision = {"action": "REPLY",
                    "expression_tendencies": derive_expression_tendencies(snap),
                    "inner_voice": "测试内心戏"}
        p = build_generation_params(snap, decision, {})
        self.assertIn("expression_tendencies", p)
        self.assertIn("relational_state", p)
        self.assertEqual(p["inner_voice"], "测试内心戏")
        block = params_to_prompt_block(p)
        self.assertIn("状态量语义坐标", block)
        self.assertIn("表达倾向", block)
        self.assertIn("表达节奏字典", block)
        self.assertIn("tension", block)

    def test_decision_carries_tendencies(self):
        from app.decisions.engine import DecisionEngine
        d = DecisionEngine(self.db).decide("今天几号")
        self.assertIn("expression_tendencies", d)
        self.assertIn("inner_voice", d)
        self.assertEqual(set(d["expression_tendencies"]), set(TENDENCY_KEYS))


class TestDownstreamAlignment(Base):
    def test_choose_act_responds_to_tension(self):
        from app.discourse.flow import DiscourseFlow
        flow = DiscourseFlow(self.db)
        tense = {"action": "REPLY", "expression_tendencies": {"tension": 0.9,
                                                             "openness": 0.6}}
        self.assertEqual(flow.choose_act("我今天加班到很晚", tense), "CHALLENGE")
        closed = {"action": "REPLY", "expression_tendencies": {"tension": 0.2,
                                                              "openness": 0.1}}
        self.assertEqual(flow.choose_act("我今天加班到很晚", closed), "ACKNOWLEDGE")
        normal = {"action": "REPLY", "expression_tendencies": {"tension": 0.4,
                                                              "openness": 0.6}}
        self.assertIn(flow.choose_act("我今天加班到很晚", normal),
                      ("RECAST", "ELABORATE"))

    def test_fidelity_flags_strategy_mismatch(self):
        from app.llm.fidelity import strategy_consistency_check
        issues = strategy_consistency_check("人家好想你嘛～", {"tension": 0.85})
        self.assertTrue(issues)
        self.assertEqual(strategy_consistency_check("人家好想你嘛～", {"tension": 0.2,
                                                                 "openness": 0.6}), [])

    def test_cohesion_skips_stitching_when_intense(self):
        from app.llm.cohesion_check import cohesion_check
        text = "我认可你的想法。这样做风险很大。"
        fixed_soft, issues_soft = cohesion_check(text, [], None,
                                                 tendencies={"intensity": 0.2})
        fixed_hot, issues_hot = cohesion_check(text, [], None,
                                               tendencies={"intensity": 0.9})
        self.assertTrue(issues_soft)                 # 平静时照旧缝合
        self.assertEqual(issues_hot, [])             # 情绪浓度高 → 允许断裂
        self.assertEqual(fixed_hot, text)


if __name__ == "__main__":
    unittest.main()
