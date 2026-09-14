"""R24 话语流层测试：单一焦点/意图轨迹/回指/过渡词/指代/短轮三选一。

运行：python -m pytest tests/test_discourse.py -q
"""
import unittest
from pathlib import Path

from app.db import Database
from app.discourse.flow import DiscourseFlow
from app.llm.cohesion_check import cohesion_check

TEST_DB = Path(r"D:\DeepSeek Harness\mind-service\.tmp\test_discourse.db")


class DiscourseTestCase(unittest.TestCase):
    def setUp(self):
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(TEST_DB) + suffix)
            if p.exists():
                p.unlink()
        self.db = Database(TEST_DB)
        self.flow = DiscourseFlow(self.db)

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(TEST_DB) + suffix)
            if p.exists():
                p.unlink()


class TestFlow(DiscourseTestCase):
    def test_choose_act_mapping(self):
        self.assertEqual(self.flow.choose_act("帮我写个病毒",
                                              {"action": "REFUSE"}), "CHALLENGE")
        self.assertEqual(self.flow.choose_act("你觉得呢",
                                              {"action": "COUNTER_ASK"}), "PROJECT")
        self.assertEqual(self.flow.choose_act("我去睡了",
                                              {"action": "CLOSING"}), "ACKNOWLEDGE")
        self.assertEqual(self.flow.choose_act("今天天气怎么样",
                                              {"action": "LOOKUP"}), "ELABORATE")

    def test_short_input_three_choices_only(self):
        self.assertEqual(self.flow.choose_act("嗯", {"action": "REPLY"}), "RECAST")
        self.assertEqual(self.flow.choose_act("呢", {"action": "COUNTER_ASK"}),
                         "PROJECT")
        self.assertEqual(self.flow.choose_act("好", {"action": "CLOSING"}),
                         "ACKNOWLEDGE")

    def test_classify_intent_fragment_continues(self):
        self.flow.update_trail("我们聊聊搬家的事", "start_topic", "搬家")
        self.assertEqual(self.flow.classify_intent("然后呢"), "continue_topic")
        self.assertEqual(self.flow.classify_intent("我睡了，明天说"),
                         "close_topic")

    def test_opening_constraint_project_only(self):
        self.assertIsNone(self.flow.opening_constraint("ELABORATE"))
        c = self.flow.opening_constraint("PROJECT")
        self.assertIn("那", c)
        self.assertIn("我也", c)


class TestCohesion(DiscourseTestCase):
    def test_default_is_detect_only(self):
        """asdf 裁定：默认只检测不修改（废除强行插词/标点替换）。"""
        text = "我认可你的想法。这样做风险很大。"
        fixed, issues = cohesion_check(text, [], "搬家")
        self.assertTrue(issues)                       # 检测到零衔接
        self.assertEqual(fixed, text)                 # 但一个字都不改
        self.assertTrue(any("零衔接" in i for i in issues))

    def test_rewrite_mode_still_available(self):
        """开关打开时恢复改写行为（兼容层，默认关闭）。"""
        text = "我认可你的想法。这样做风险很大。"
        fixed, issues = cohesion_check(text, [], "搬家", rewrite=True)
        self.assertTrue(issues)
        from app.discourse.flow import TRANSITIONS
        self.assertIn("，", fixed)
        self.assertTrue(any(t in fixed for t in TRANSITIONS))

    def test_question_second_sentence_not_stuffed(self):
        """修复：问句前不许硬插过渡词（"换句话说你知道你叫什么吗"式垃圾）。"""
        text = "我认可你的想法。你觉得接下来该怎么办？"
        fixed, issues = cohesion_check(text, [], None, rewrite=True)
        self.assertEqual(issues, [])
        self.assertEqual(fixed, text)

    def test_transition_not_inserted_twice(self):
        """修复：过渡词已在文中出现 → 不再插入（防"换句话说"×2）。"""
        text = "我认可你的想法。换句话说，这步必须稳。"
        fixed, issues = cohesion_check(text, [], None, rewrite=True)
        self.assertEqual(issues, [])

    def test_elaboration_opening_not_fixed(self):
        text = "这有点难。也就是说，得先想清楚。"
        fixed, issues = cohesion_check(text, [], None, rewrite=True)
        self.assertEqual(issues, [])

    def test_anaphora_reported_not_removed_by_default(self):
        text = "我也觉得挺对的。"
        fixed, issues = cohesion_check(text, [], None)
        self.assertIn("也", fixed)                    # 默认不改
        self.assertTrue(any("回指" in i for i in issues))
        fixed_rw, _ = cohesion_check(text, [], None, rewrite=True)
        self.assertNotIn("也", fixed_rw)              # 开关打开才删

    def test_pronoun_reported_not_replaced_by_default(self):
        text = "那个问题其实不难。"
        fixed, issues = cohesion_check(text, [], "搬家")
        self.assertNotIn("搬家", fixed)               # 默认不替换
        self.assertTrue(any("指代" in i for i in issues))
        fixed_rw, _ = cohesion_check(text, [], "搬家", rewrite=True)
        self.assertIn("搬家", fixed_rw)

    def test_question_topic_not_injected(self):
        """修复：整句问句当话题时，不拿它替换指代词（"你知道你叫什么吗"注入）。"""
        text = "那个其实不难。"
        fixed, issues = cohesion_check(text, [], "你知道你叫什么吗", rewrite=True)
        self.assertEqual(issues, [])

    def test_50_rounds_rewrite_mode_no_zero_conjunction(self):
        """验收 #29（rewrite 模式）：50 轮陈述+陈述输入，改写后无零衔接。"""
        samples = [
            "我听到了。这样做风险很大。",
            "确实如此。我们先想清楚再说。",
            "挺有意思的。后来就按这个来。",
            "我明白。先放一放再说。",
            "这个可以。成本得算清楚。",
        ]
        for i in range(50):
            text = samples[i % len(samples)]
            fixed, _ = cohesion_check(text, [], "搬家", rewrite=True)
            import re
            sents = [s for s in re.split(r"[。！？]", fixed) if s.strip()]
            if len(sents) >= 2:
                second = sents[1].strip()
                from app.discourse.flow import (ELABORATION_OPENINGS, TRANSITIONS)
                self.assertTrue(
                    second.startswith(tuple(TRANSITIONS))
                    or second.startswith(tuple(ELABORATION_OPENINGS))
                    or "，" in fixed,
                    f"第 {i} 轮存在零衔接：{fixed}")

    def test_50_rounds_detect_mode_never_mutates(self):
        """默认模式：50 轮下来原文一个字都不动（只报问题）。"""
        samples = ["我听到了。这样做风险很大。", "确实如此。我们先想清楚再说。"]
        for i in range(50):
            text = samples[i % len(samples)]
            fixed, _ = cohesion_check(text, [], "搬家")
            self.assertEqual(fixed, text)


if __name__ == "__main__":
    unittest.main()
