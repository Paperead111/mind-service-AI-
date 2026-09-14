"""批 4 隐患修复验收：双轨速度对齐 / attachment 看方向 / 插话频率 OR /
生长质量闸 / 节奏正向校验（该拉扯时没拉扯 → 强制重生成）。

运行：python -m pytest tests/test_emotion_hidden_fixes.py -q
"""
import asyncio
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.db import Database
from app.emotion.state import MAX_DIM_DELTA, EmotionSystem
from app.llm.fidelity import rhythm_consistency_check
from app.proactive.engine import HeartbeatEngine
from app.proactive.settings import set_setting

TZ = ZoneInfo("Asia/Shanghai")
TEST_DB = Path(r"D:\DeepSeek Harness\mind-service\.tmp\test_hidden_fixes.db")


async def fake_compose(messages):
    return "对了，我想起一件事——上次那个方案我又琢磨了一下。"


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


class TestTwoTrackAlignment(Base):
    """核心问题：8 维快跟随（0.6 无门控）vs 效价慢跟随（±0.12 门控）→ 显示错位。"""

    def test_dim_change_respects_cap_and_gate(self):
        emo = EmotionSystem(self.db)
        emo.state()
        emo.perceive("我难过死了", detected={
            "emotion": "sadness", "emotion_cn": "悲伤", "intensity": 90.0,
            "valence": -0.6, "arousal": 0.3})
        s = emo.state()
        # 单轮 8 维变化不超过 MAX_DIM_DELTA（原来 0.6 混合会一次冲到 0.54）
        self.assertLessEqual(s["sadness"], MAX_DIM_DELTA + 1e-6)

    def test_dominant_does_not_outrun_valence(self):
        """修掉"主导情绪：悲伤 / 效价 0.077"的错位：一轮负面输入后不该立刻标悲伤。"""
        emo = EmotionSystem(self.db)
        emo.state()
        emo.perceive("我难过死了", detected={
            "emotion": "sadness", "emotion_cn": "悲伤", "intensity": 90.0,
            "valence": -0.6, "arousal": 0.3})
        s = emo.state()
        self.assertGreaterEqual(s["valence"], -0.1)     # 效价还没怎么动
        self.assertEqual(s["dominant"], "平静")          # 主导情绪也不该抢跑

    def test_both_tracks_converge_together(self):
        """多轮后两轨一起到位：8 维起来了，效价也确实负了。"""
        emo = EmotionSystem(self.db)
        emo.state()
        for _ in range(6):
            emo.perceive("我很难过", detected={
                "emotion": "sadness", "emotion_cn": "悲伤", "intensity": 90.0,
                "valence": -0.6, "arousal": 0.3})
        s = emo.state()
        self.assertGreater(s["sadness"], 0.4)
        self.assertLess(s["valence"], -0.15)
        self.assertEqual(s["dominant"], "悲伤")


class TestAttachmentDirection(Base):
    """隐患1：攻击越激烈依恋越深 → 改成对偶（正面升、负面降）。"""

    def test_negative_input_does_not_deepen_attachment(self):
        emo = EmotionSystem(self.db)
        emo.state()
        for _ in range(5):
            emo.perceive("我气死了", detected={
                "emotion": "anger", "emotion_cn": "愤怒", "intensity": 90.0,
                "valence": -0.7, "arousal": 0.9})
        self.assertLess(emo.state()["attachment"], 0.5)

    def test_positive_input_deepens_attachment(self):
        emo = EmotionSystem(self.db)
        emo.state()
        for _ in range(5):
            emo.perceive("我特别开心", detected={
                "emotion": "joy", "emotion_cn": "喜悦", "intensity": 90.0,
                "valence": 0.8, "arousal": 0.7})
        self.assertGreater(emo.state()["attachment"], 0.5)

    def test_low_intensity_does_not_move_attachment(self):
        emo = EmotionSystem(self.db)
        emo.state()
        emo.perceive("还行", detected={
            "emotion": "joy", "emotion_cn": "喜悦", "intensity": 20.0,
            "valence": 0.8, "arousal": 0.3})
        self.assertEqual(emo.state()["attachment"], 0.5)


class TestInterjectionFrequencyOr(Base):
    """隐患2：时间与轮次双重 AND → 改成 OR（时间够 或 聊够 5 轮）。"""

    def setUp(self):
        super().setUp()
        self.engine = HeartbeatEngine(self.db, None, None)
        self.now = datetime.now(TZ).replace(hour=15, minute=0, second=0, microsecond=0)

    def _scene(self, last_inj_minutes_ago, user_turns_since):
        conn = self.db.conn()
        set_setting("last_user_message_at",
                    (self.now - timedelta(seconds=240)).isoformat(timespec="seconds"),
                    self.db)
        if last_inj_minutes_ago is not None:
            set_setting("last_interjection_at",
                        (self.now - timedelta(minutes=last_inj_minutes_ago))
                        .isoformat(timespec="seconds"), self.db)
        # 插话之后的用户发言（先写），最后一条必须是她自己的回复
        for i in range(user_turns_since):
            conn.execute(
                "INSERT INTO conversations (role, content, ts) VALUES ('user', ?, ?)",
                (f"第{i}句", (self.now - timedelta(minutes=last_inj_minutes_ago or 1)
                              + timedelta(seconds=i + 1)).isoformat(timespec="seconds")))
        conn.execute(
            "INSERT INTO conversations (role, content, ts) VALUES ('assistant', ?, ?)",
            ("先别急着定，你想清楚最在意什么了吗",
             (self.now - timedelta(seconds=120)).isoformat(timespec="seconds")))
        conn.execute(
            "INSERT INTO thoughts (content, source, surfaced, created_at)"
            " VALUES (?, 'flow', 0, ?)",
            ("我在想她说的换工作这件事，其实还有一层没说",
             self.now.isoformat(timespec="seconds")))
        conn.commit()

    def _run(self):
        return asyncio.run(self.engine.run(now=self.now, compose=fake_compose))

    def test_time_ok_but_few_turns_still_interjects(self):
        """时间够（30 分钟）但只说了 2 句 → 也允许插话（旧逻辑会拒绝）。"""
        self._scene(last_inj_minutes_ago=30, user_turns_since=2)
        out = self._run()
        self.assertEqual(out["interjected"], 1)

    def test_many_turns_but_short_gap_still_interjects(self):
        """只过了 5 分钟但已经聊了 6 句 → 也允许插话。"""
        self._scene(last_inj_minutes_ago=5, user_turns_since=6)
        out = self._run()
        self.assertEqual(out["interjected"], 1)

    def test_neither_condition_blocks(self):
        """既没到时间、也没聊够 → 不插话。"""
        self._scene(last_inj_minutes_ago=5, user_turns_since=2)
        out = self._run()
        self.assertEqual(out["interjected"], 0)
        self.assertIn("时间没到", out["skipped"])


class TestGrowthQualityGate(Base):
    """隐患3：防名词堆（弱连接不新建 + 必须有真实锚点 + 新边低困惑）。"""

    def _say(self, text):
        self.db.conn().execute(
            "INSERT INTO conversations (session_id, role, content, is_degraded, ts)"
            " VALUES ('local','user',?,0,?)",
            (text, datetime.now().astimezone().isoformat(timespec="seconds")))
        self.db.conn().commit()

    def test_island_concept_not_grown_without_anchor(self):
        """对话里没有任何已知概念的锚点 → 不长孤岛节点。"""
        from app.cognition.network import grow_from_conversation
        self._say("波斯菊这种花据说很好养")
        self._say("波斯菊颜色也挺多的")
        out = grow_from_conversation(self.db)
        self.assertEqual(out["new_nodes"], [])
        self.assertGreaterEqual(out["skipped_no_anchor"], 1)

    def test_weak_similarity_counts_as_known(self):
        """与已有节点弱相似（0.3~0.5）→ 只加激活，不新建。"""
        from app.cognition.network import add_node, grow_from_conversation
        add_node("concept", "concept:摄影构图", database=self.db)
        self._say("摄影构图这事我又想了想")
        self._say("摄影构图还是得练")
        out = grow_from_conversation(self.db)
        self.assertFalse(any("摄影构" in n for n in out["new_nodes"]))

    def test_new_edge_low_pred_error(self):
        """新长出的边 pred_error 低于种子边（不抢 G 的注意力）。"""
        from app.cognition.network import GROW_EDGE_PE, add_node, grow_from_conversation
        add_node("concept", "concept:搬家", database=self.db)
        self._say("搬家的时候我又想到紫罗兰这盆花")
        self._say("紫罗兰搬过去能不能活")
        out = grow_from_conversation(self.db)
        self.assertTrue(out["new_nodes"], out)
        pe = self.db.conn().execute(
            "SELECT pred_error FROM graph_edges WHERE src=?",
            (out["new_nodes"][0],)).fetchone()["pred_error"]
        self.assertEqual(pe, GROW_EDGE_PE)
        self.assertLess(pe, 0.3)


class TestRhythmHardConstraint(Base):
    """隐患4：RHYTHM_LEGEND 从建议变硬约束（该拉扯时没拉扯 → 未达标）。"""

    def test_flat_reply_fails_when_most_strained(self):
        issues = rhythm_consistency_check("我明白你的意思，我们改天再聊。",
                                          {"tension": 0.9, "intensity": 0.9})
        self.assertTrue(issues)
        self.assertIn("节奏未达标", issues[0])

    def test_ellipsis_passes(self):
        self.assertEqual(rhythm_consistency_check("我没否认。但你先说清楚……",
                                                  {"tension": 0.8, "intensity": 0.8}),
                         [])

    def test_half_sentence_passes(self):
        self.assertEqual(rhythm_consistency_check("我不想说这些，除非",
                                                  {"tension": 0.8, "intensity": 0.8}),
                         [])

    def test_calm_state_no_requirement(self):
        self.assertEqual(rhythm_consistency_check("我明白你的意思，我们改天再聊。",
                                                  {"tension": 0.3, "intensity": 0.3}),
                         [])


class TestNeutralInputRegression(Base):
    """隐患A：中性输入不再让 8 维停在原地（旧代码 detect=None 直接 return）。"""

    def test_dims_fall_on_neutral_input(self):
        emo = EmotionSystem(self.db)
        emo.state()
        for _ in range(4):
            emo.perceive("我难过死了", detected={
                "emotion": "sadness", "emotion_cn": "悲伤", "intensity": 90.0,
                "valence": -0.6, "arousal": 0.3})
        high = emo.state()["sadness"]
        self.assertGreater(high, 0.3)
        # 中性输入（detect 返回 None）→ 立刻向 0 回归
        r = emo.perceive("我还好")
        self.assertIsNone(r["emotion"])
        low = emo.state()["sadness"]
        self.assertLess(low, high)

    def test_neutral_input_pulls_valence_to_baseline(self):
        emo = EmotionSystem(self.db)
        emo.state()
        self.db.conn().execute("UPDATE emotion_state SET valence=-0.6 WHERE id=1")
        self.db.conn().commit()
        emo.perceive("今天几号")
        self.assertGreater(emo.state()["valence"], -0.6)

    def test_dominant_returns_calm_after_neutral(self):
        emo = EmotionSystem(self.db)
        emo.state()
        for _ in range(6):
            emo.perceive("我难过死了", detected={
                "emotion": "sadness", "emotion_cn": "悲伤", "intensity": 90.0,
                "valence": -0.6, "arousal": 0.3})
        self.assertEqual(emo.state()["dominant"], "悲伤")
        for _ in range(10):
            emo.perceive("今天几号")      # 中性轮 ×0.85 逐轮回归
        self.assertEqual(emo.state()["dominant"], "平静")


class TestAttachmentUsesRawValence(Base):
    """隐患C：attachment 方向用当前轮原始 valence（不再吃感知层 1~2 轮滞后）。"""

    def test_direction_follows_this_round_not_blended(self):
        emo = EmotionSystem(self.db)
        emo.state()
        # 先一轮强正面（感知层带上惯性）
        emo.perceive("我特别开心", detected={
            "emotion": "joy", "emotion_cn": "喜悦", "intensity": 90.0,
            "valence": 0.8, "arousal": 0.7})
        att_after_joy = emo.state()["attachment"]
        # 紧接着一轮强负面：感知层混合值可能仍偏正，但方向必须跟当前轮
        emo.perceive("我很生气", detected={
            "emotion": "anger", "emotion_cn": "愤怒", "intensity": 90.0,
            "valence": -0.7, "arousal": 0.9})
        self.assertLess(emo.state()["attachment"], att_after_joy)


class TestRhythmUnresolvedFlag(Base):
    """隐患B：重生成后仍不合格 → 记录 rhythm_unresolved（不无限重试）。"""

    def test_regen_records_unresolved(self):
        import asyncio
        from types import SimpleNamespace

        import app.api as api
        import app.llm.fidelity as fidelity

        flat = "我明白你的意思，我们改天再聊吧。"

        class FakeClient:
            configured = True

            async def chat(self, messages, temperature=None):
                return flat       # 重生成后依然没有省略号/半截话

        async def fake_judge(reply, message, persona, client):
            return {"score": 5, "verdict": "keep", "issues": []}

        old_client, old_judge = api.client, fidelity.judge_fidelity
        api.client, fidelity.judge_fidelity = FakeClient(), fake_judge
        try:
            ctx = {"reply": flat, "decision": {}, "trail": [], "snap": {"valence": 0.0},
                   "req": SimpleNamespace(message="你到底怎么想的", history=[]),
                   "gen_sys_prompt": "系统提示", "temperature": 0.7}
            ctx["decision"]["expression_tendencies"] = {"tension": 0.9,
                                                        "intensity": 0.9,
                                                        "openness": 0.6}
            asyncio.run(api._hook_fidelity(ctx))
        finally:
            api.client, fidelity.judge_fidelity = old_client, old_judge
        f = ctx["decision"].get("fidelity") or {}
        self.assertTrue(f.get("regenerated"))
        self.assertTrue(f.get("rhythm_unresolved"))


class TestHealthMetrics(Base):
    """观察1：体检报告带插话/主动/生长读数，供调阈值。"""

    def test_metrics_present(self):
        from app.life.health import daily_health_check
        r = daily_health_check(self.db)
        self.assertIn("metrics", r)
        for k in ("interjection_24h", "proactive_24h", "graph_grown_1h"):
            self.assertIn(k, r["metrics"])

    def test_interjection_counted(self):
        from app.life.health import daily_health_check
        from datetime import datetime as _dt
        self.db.conn().execute(
            "INSERT INTO shadow_log (trigger_type, source_ref, conf, planned_message, ts)"
            " VALUES ('interjection','src',0.7,'测试插话',?)",
            (_dt.now().astimezone().isoformat(timespec="seconds"),))
        self.db.conn().commit()
        r = daily_health_check(self.db)
        self.assertEqual(r["metrics"]["interjection_24h"], 1)


if __name__ == "__main__":
    unittest.main()
