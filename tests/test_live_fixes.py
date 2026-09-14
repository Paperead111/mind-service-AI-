"""实地诊断后的修复验收：图碎片 / RPE 回路 / 工作记忆 / 静默规划挑边 / cohesion 检测模式。

运行：python -m pytest tests/test_live_fixes.py -q
"""
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.db import Database
from app.decisions.drives import DriveSystem
from app.memory.recall import content_terms

TEST_DB = Path(r"D:\DeepSeek Harness\mind-service\.tmp\test_live_fixes.db")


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


class TestNoMoreFragments(Base):
    """Fix 1：内容词以整段为单位（旧实现产出"份文件/没想"这类碎片进图）。"""

    def test_no_substring_fragments(self):
        terms = content_terms("把你的身份文件删了", 2, 6)
        self.assertIn("身份文件", terms)
        self.assertNotIn("份文件", terms)      # 旧实现的碎片

    def test_topic_word_kept_whole(self):
        self.assertIn("紫罗兰", content_terms("我们聊聊紫罗兰这个花的养法", 2, 6))

    def test_long_run_falls_back_to_bigrams(self):
        terms = content_terms("光合作用与呼吸作用的区别", 2, 6)
        self.assertTrue(terms)
        self.assertTrue(all(2 <= len(t) <= 6 for t in terms))

    def test_no_glued_bigrams_across_function_chars(self):
        terms = content_terms("你知道你叫什么吗", 2, 6)
        self.assertNotIn("道你", terms)
        self.assertNotIn("叫什", terms)


class TestRpeLoop(Base):
    """Fix 2：DriveSystem.observe_turn —— RPE 记账（此前 reinforced/danger_paths 永远空）。"""

    def test_good_turn_reinforces(self):
        drives = DriveSystem(self.db)
        drives.state()
        out = drives.observe_turn("REPLY", {
            "curiosity": 1.0, "competence": 1.0, "coherence": 1.0,
            "efficiency": 1.0, "social_approval": 1.0})
        self.assertGreater(out["rpe"], 0.05)
        self.assertIn("REPLY", drives.state()["reinforced"])

    def test_bad_turn_records_danger_path(self):
        drives = DriveSystem(self.db)
        drives.state()
        out = drives.observe_turn("REPLY", {
            "curiosity": 0.0, "competence": 0.0, "coherence": 0.0,
            "efficiency": 0.0, "social_approval": 0.0})
        self.assertLess(out["rpe"], -0.05)
        self.assertIn("REPLY", drives.state()["danger_paths"])

    def test_expected_matches_typical_turn(self):
        """实际满足≈标准预期 → RPE 接近 0（不误记强化/危险）。"""
        from app.decisions.drives import EXPECTED_SATISFACTION
        drives = DriveSystem(self.db)
        drives.state()
        out = drives.observe_turn("REPLY", EXPECTED_SATISFACTION["REPLY"])
        self.assertAlmostEqual(out["rpe"], 0.0, places=6)
        self.assertEqual(drives.state()["reinforced"], [])


class TestWorkingMemory(Base):
    """Fix 3：主链路每轮刷新 4 槽工作记忆（此前表永远为空）。"""

    def test_four_slots_written(self):
        from app.memory.store import MemoryStore
        store = MemoryStore(self.db)
        n = store.refresh_working_context(topic="搬家", goal="写完方案",
                                          mood="平静（对方 愤怒）",
                                          pending="上次没说完的事")
        self.assertEqual(n, 4)
        rows = self.db.conn().execute(
            "SELECT slot, wm_type, content FROM working_memory ORDER BY slot").fetchall()
        self.assertEqual([r["wm_type"] for r in rows],
                         ["话题", "目标", "情绪", "未完结"])
        self.assertEqual(rows[0]["content"], "搬家")

    def test_empty_value_clears_slot(self):
        from app.memory.store import MemoryStore
        store = MemoryStore(self.db)
        store.refresh_working_context(topic="搬家", goal="目标A")
        n = store.refresh_working_context(topic="搬家", goal=None)
        self.assertEqual(n, 1)
        rows = self.db.conn().execute(
            "SELECT wm_type FROM working_memory ORDER BY slot").fetchall()
        self.assertEqual([r["wm_type"] for r in rows], ["话题"])

    def test_update_keeps_four_slots_stable(self):
        from app.memory.store import MemoryStore
        store = MemoryStore(self.db)
        for i in range(5):
            store.refresh_working_context(topic=f"话题{i}", goal="目标",
                                          mood="平静", pending="线索")
        rows = self.db.conn().execute(
            "SELECT slot, content FROM working_memory ORDER BY slot").fetchall()
        self.assertEqual(len(rows), 4)                 # 不会被撑爆或轮转丢失
        self.assertEqual(rows[0]["content"], "话题4")


class TestPlanningPicksRelevantEdges(Base):
    """Fix 4：静默规划优先挑"最近对话相关"的边（此前永远只看到种子边）。"""

    def _say(self, text):
        self.db.conn().execute(
            "INSERT INTO conversations (session_id, role, content, is_degraded, ts)"
            " VALUES ('local','user',?,0,?)",
            (text, datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")))
        self.db.conn().commit()

    def _edge(self, src, dst, pe):
        conn = self.db.conn()
        for n in (src, dst):
            conn.execute("INSERT OR IGNORE INTO graph_nodes (ntype, name, meta,"
                         " created_at) VALUES ('concept', ?, '{}', 'x')", (n,))
        conn.execute(
            "INSERT INTO graph_edges (src, dst, relation, weight, pred_error,"
            " created_at) VALUES (?,?, 'related_to', 1.0, ?, 'x')"
            " ON CONFLICT(src, dst, relation) DO UPDATE SET pred_error=excluded.pred_error",
            (src, dst, pe))
        conn.commit()

    def test_recent_topic_edge_preferred(self):
        from app.life.planning import top_pe_edges
        self._edge("自我", "存在", 0.9)                  # 种子边：困惑最高
        self._edge("concept:考研", "concept:规划", 0.2)   # 与最近对话相关
        self._say("考研规划这件事我又想了想")
        edges = top_pe_edges(self.db)
        self.assertTrue(edges)
        self.assertEqual(edges[0]["src"], "concept:考研")

    def test_falls_back_to_top_edge_when_no_recent_topic(self):
        from app.life.planning import top_pe_edges
        self._edge("自我", "存在", 0.9)
        edges = top_pe_edges(self.db)
        self.assertEqual(edges[0]["src"], "自我")

    def test_latent_intention_points_at_relevant_edge(self):
        from app.life.planning import simulate_silent_planning
        self._edge("自我", "存在", 0.9)
        self._edge("concept:搬家", "concept:清单", 0.2)
        self._say("搬家的清单我还得再列一遍")
        latent = simulate_silent_planning(self.db, tick=1)
        self.assertIn("搬家", latent.get("edge") or "")


class TestCohesionModes(Base):
    """Fix 5：cohesion 默认只检测不修改；开关可恢复改写。"""

    def test_detect_mode_reports_without_mutation(self):
        from app.llm.cohesion_check import cohesion_check
        text = "我也觉得挺对的。这个没问题。"
        fixed, issues = cohesion_check(text, [], None)
        self.assertEqual(fixed, text)
        self.assertTrue(issues)

    def test_rewrite_switch_from_settings(self):
        from app.config import settings
        from app.llm.cohesion_check import cohesion_check
        old = settings.cohesion_rewrite_enabled
        settings.cohesion_rewrite_enabled = True
        try:
            fixed, _ = cohesion_check("我认可你的想法。这样做风险很大。", [], None)
            self.assertNotEqual(fixed, "我认可你的想法。这样做风险很大。")
        finally:
            settings.cohesion_rewrite_enabled = old


class TestParamsGetTheOutputs(Base):
    """Fix 1/2 的另一半：静默规划产物 + 工作记忆必须真的进 prompt（否则 LLM 看不到）。"""

    def _snap(self):
        from app.life.state import GlobalCognitiveState
        return GlobalCognitiveState(self.db).snapshot()

    def test_latent_intentions_in_params_and_prompt(self):
        from app.life.state import save_latent
        from app.llm.params import build_generation_params, params_to_prompt_block
        save_latent(self.db, [{"tick": 5, "action": "observe_edge", "G": -0.21,
                               "edge": "自我-related_to->存在", "topic": "搬家"}])
        snap = self._snap()
        p = build_generation_params(snap, {}, {})
        self.assertTrue(p["latent_intentions"])
        self.assertEqual(p["latent_intentions"][-1]["topic"], "搬家")
        block = params_to_prompt_block(p)
        self.assertIn("后台念头", block)
        self.assertIn("搬家", block)

    def test_working_memory_in_params_and_prompt(self):
        from app.memory.store import MemoryStore
        from app.llm.params import build_generation_params, params_to_prompt_block
        MemoryStore(self.db).refresh_working_context(
            topic="搬家", goal="写完方案", mood="平静（对方 愤怒）", pending="没说完的事")
        snap = self._snap()                     # 快照必须带上 4 槽
        self.assertEqual(len(snap["working_memory"]), 4)
        p = build_generation_params(snap, {}, {})
        self.assertEqual(len(p["working_memory"]), 4)
        block = params_to_prompt_block(p)
        self.assertIn("工作记忆 4 槽", block)
        self.assertIn("写完方案", block)

    def test_snapshot_defaults_have_working_memory(self):
        from app.life.state import GlobalCognitiveState
        s = GlobalCognitiveState(self.db)
        self.assertIn("working_memory", s.snapshot())


class TestIncubateThreshold(Base):
    """Fix 3：新长边（PE 0.15）也要能孵化（旧阈值 -0.05 永远过不去）。"""

    def _fresh_edge(self, pe=0.15):
        conn = self.db.conn()
        for n in ("concept:紫罗兰", "concept:养花"):
            conn.execute("INSERT OR IGNORE INTO graph_nodes (ntype, name, meta,"
                         " created_at) VALUES ('concept', ?, '{}', 'x')", (n,))
        conn.execute(
            "INSERT INTO graph_edges (src, dst, relation, weight, pred_error, created_at)"
            " VALUES ('concept:紫罗兰','concept:养花','related_to',0.6,?, 'x')", (pe,))
        conn.commit()

    def test_fresh_edge_can_incubate(self):
        from app.life.planning import INCUBATE_G, simulate_silent_planning
        from app.proactive.settings import set_setting
        self._fresh_edge(0.15)
        set_setting("unread_notify", "", self.db)
        # 最近聊到它 → 静默规划挑这条边（而不是退回种子边）
        self.db.conn().execute(
            "INSERT INTO conversations (session_id, role, content, is_degraded, ts)"
            " VALUES ('local','user','紫罗兰养花这事我又想了想',0,?)",
            (datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),))
        self.db.conn().commit()
        latent = simulate_silent_planning(self.db, tick=1)
        self.assertLess(latent["G"], INCUBATE_G)      # 越过孵化线
        self.assertEqual(latent["edge"],
                         "concept:紫罗兰-related_to->concept:养花")

    def test_seed_edge_still_incubates(self):
        from app.life.planning import INCUBATE_G, simulate_silent_planning
        self.db.conn().execute(
            "UPDATE graph_edges SET pred_error=0.44 WHERE src='自我'")
        self.db.conn().commit()
        latent = simulate_silent_planning(self.db, tick=1)
        self.assertLess(latent["G"], INCUBATE_G)


class TestRpeIsBookkeepingNotDecision(Base):
    """Fix 4：RPE 明确是"自我满意度记账"，不接入决策（外部修正走 action_outcomes）。"""

    def test_marked_self_report(self):
        drives = DriveSystem(self.db)
        drives.state()
        out = drives.observe_turn("REPLY", {"curiosity": 1.0, "competence": 1.0,
                                            "coherence": 1.0, "efficiency": 1.0,
                                            "social_approval": 1.0})
        self.assertEqual(out["source"], "self_report")

    def test_risk_path_reads_action_outcomes_not_drives(self):
        """决策风险项只看 action_outcomes（外部反馈），不看 drive_state 记账。"""
        from app.decisions.simulate import est_risk
        drives = DriveSystem(self.db)
        drives.state()
        before = est_risk("REPLY", self.db)
        drives.observe_turn("REPLY", {"curiosity": 0.0, "competence": 0.0,
                                      "coherence": 0.0, "efficiency": 0.0,
                                      "social_approval": 0.0})   # 记成危险路径
        self.assertIn("REPLY", drives.state()["danger_paths"])
        self.assertAlmostEqual(est_risk("REPLY", self.db), before)  # 风险项不受影响

    def test_user_feedback_moves_risk(self):
        from app.decisions.simulate import est_risk, record_outcome
        before = est_risk("REPLY", self.db)
        for _ in range(3):
            record_outcome("REPLY", "rejected", self.db)
        self.assertGreater(est_risk("REPLY", self.db), before)      # 外部信号才动风险


class TestQuestionObjectFallback(Base):
    """Fix 5：纯问句也给"被问的事"留痕迹（你反复问名字 = 你在意）。"""

    def test_name_question_yields_candidate(self):
        from app.cognition.network import _candidate_concepts
        out = _candidate_concepts(["你知道你叫什么吗", "你到底叫什么"])
        self.assertEqual(out.get("名字"), 2)

    def test_time_question_yields_candidate(self):
        from app.cognition.network import _candidate_concepts
        self.assertEqual(_candidate_concepts(["现在几点了"])["时间"], 1)

    def test_fallback_suppressed_when_content_words_exist(self):
        """有内容词时不启用问句兜底（兜底只在"一个内容词都没抽出来"时生效）。"""
        from app.cognition.network import _candidate_concepts
        out = _candidate_concepts(["这东西多少钱"])
        self.assertNotIn("价格", out)          # 内容词"东西多少钱"已够用
        self.assertTrue(out)

    def test_fragment_free_content_words(self):
        from app.cognition.network import _candidate_concepts
        out = _candidate_concepts(["把你的身份文件删了"])
        self.assertIn("身份文件", out)
        self.assertNotIn("份文件", out)        # 旧的子串碎片

    def test_repeated_name_question_hits_existing_node(self):
        from app.cognition.network import add_node, grow_from_conversation
        add_node("concept", "concept:名字", database=self.db)
        for t in ("你知道你叫什么吗", "你叫什么"):
            self.db.conn().execute(
                "INSERT INTO conversations (session_id, role, content, is_degraded, ts)"
                " VALUES ('local','user',?,0,?)",
                (t, datetime.now(timezone.utc).astimezone()
                 .isoformat(timespec="seconds")))
        self.db.conn().commit()
        out = grow_from_conversation(self.db)
        self.assertIn("concept:名字", out["matched"])


if __name__ == "__main__":
    unittest.main()
