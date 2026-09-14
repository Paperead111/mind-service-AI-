"""动机层：五维驱动向量 + RPE（奖励预测误差）。

V(s) = Σ 驱动_i × 预期满足_i；RPE = R(s′) − V(s)
RPE > 0 → 强化该路径；RPE < −0.2 → 标记危险路径。
状态持久化在 drive_state 单行表。
"""
import json
from datetime import datetime, timezone

from app.db import Database, db
from app.logging_setup import log_event

DIMS = ("curiosity", "competence", "coherence", "efficiency", "social_approval")
RPE_REINFORCE = 0.05
RPE_DANGER = -0.20

# 饱和防护：curiosity 每 tick 向基线回归（×0.97^分钟当量，下限 0.5）
CURIOSITY_DECAY = 0.97
CURIOSITY_FLOOR = 0.5

# 各行动的"标准预期满足"（V(s) 的预期侧）：实际低于它 → 负 RPE → 记危险路径
EXPECTED_SATISFACTION = {
    "REPLY": {"curiosity": 0.3, "competence": 0.4, "coherence": 0.5,
              "efficiency": 0.6, "social_approval": 0.5},
    "COUNTER_ASK": {"curiosity": 0.6, "competence": 0.3, "coherence": 0.4,
                    "efficiency": 0.5, "social_approval": 0.4},
    "LOOKUP": {"curiosity": 0.5, "competence": 0.7, "coherence": 0.5,
               "efficiency": 0.5, "social_approval": 0.4},
    "SKILL": {"curiosity": 0.4, "competence": 0.7, "coherence": 0.5,
              "efficiency": 0.6, "social_approval": 0.4},
    "REFUSE": {"curiosity": 0.1, "competence": 0.5, "coherence": 0.7,
               "efficiency": 0.5, "social_approval": 0.2},
    "CONTEST": {"curiosity": 0.2, "competence": 0.4, "coherence": 0.6,
                "efficiency": 0.4, "social_approval": 0.3},
    "CLOSING": {"curiosity": 0.1, "competence": 0.3, "coherence": 0.5,
                "efficiency": 0.7, "social_approval": 0.4},
    "SILENCE": {"curiosity": 0.1, "competence": 0.2, "coherence": 0.4,
                "efficiency": 0.8, "social_approval": 0.3},
}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class DriveSystem:
    def __init__(self, database: Database | None = None):
        self.db = database or db

    def state(self) -> dict:
        conn = self.db.conn()
        row = conn.execute("SELECT * FROM drive_state WHERE id=1").fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO drive_state (id, updated_at) VALUES (1, ?)", (_now(),)
            )
            conn.commit()
            row = conn.execute("SELECT * FROM drive_state WHERE id=1").fetchone()
        state = {d: row[d] for d in DIMS}
        for k in ("reinforced", "suppressed", "danger_paths"):
            try:
                state[k] = json.loads(row[k])
            except (json.JSONDecodeError, TypeError):
                state[k] = []
        return state

    def nudge(self, deltas: dict) -> dict:
        """驱动微调：按增量调整驱动值（0~1 钳制），返回新状态。"""
        conn = self.db.conn()
        self.state()  # 确保单行存在
        for k, v in deltas.items():
            if k in DIMS:
                new = round(max(0.0, min(1.0, self.state()[k] + v)), 4)
                conn.execute(f"UPDATE drive_state SET {k}=? WHERE id=1", (new,))
        conn.execute("UPDATE drive_state SET updated_at=? WHERE id=1", (_now(),))
        conn.commit()
        return self.state()

    def expected_value(self, expected: dict) -> float:
        """V(s) = Σ 驱动_i × 预期满足_i。expected 只给部分维度也 OK。"""
        state = self.state()
        return sum(state[d] * expected.get(d, 0.0) for d in DIMS)

    def observe(self, actual: dict, action: str) -> float:
        """回合结束：R(s′) 计算 + RPE 更新 + 强化/危险路径记录。返回 rpe。"""
        reward = sum(self.state()[d] * actual.get(d, 0.0) for d in DIMS)
        expected = self.state().get("_last_expected", None)
        # 简化：RPE 以"实际满足 − 上次预期"计算，预期存于调用方传入
        rpe = reward - expected if expected is not None else 0.0
        self.update_rpe(rpe, action)
        return rpe

    def decay(self, elapsed_seconds: float, database: Database | None = None) -> dict:
        """tick 钩子：curiosity 向 0.5 回归（×0.97^分钟当量）。
        修复：nudge 只加不减 → 几十轮后 curiosity 卡死在 1.0 变成噪声。"""
        dbx = database or self.db
        s = self.state()
        factor = CURIOSITY_DECAY ** max(0.0, elapsed_seconds / 60.0)
        new = round(max(CURIOSITY_FLOOR, s["curiosity"] * factor), 4)
        if new >= s["curiosity"]:
            return {"curiosity": s["curiosity"], "decayed": False}
        dbx.conn().execute(
            "UPDATE drive_state SET curiosity=?, updated_at=? WHERE id=1",
            (new, _now()))
        dbx.conn().commit()
        log_event("drives_decay", before=s["curiosity"], after=new,
                  msg=f"curiosity 饱和防护：{s['curiosity']} → {new}")
        return {"curiosity": new, "decayed": True}

    def observe_turn(self, action: str, satisfaction: dict,
                     database: Database | None = None) -> dict:
        """回合结束 RPE（修复：observe() 从未被主链路调用 → reinforced/danger_paths 永远是空）。

        **定性（重要）：这是「自我满意度记账」，不是决策依据。**
        V 与 R 同源（都来自规则），会形成"系统给自己打分"的闭环：
        好行动一路 reinforce、坏行动一路 danger，没有外部修正。
        因此它**不接入决策**——决策的风险项走 `action_outcomes`（est_risk 的被拒率，
        由用户反馈 /v1/decision/outcome 写入，那才是外部信号）。
        事件里带 source=self_report 以便日后换成"用户下一轮反应"作为 R。

        V(s) = Σ 驱动 × 标准预期满足（EXPECTED_SATISFACTION）
        R(s′) = Σ 驱动 × 本轮实际满足（调用方按可观测量给：连贯/称职/好奇/高效/被接受）
        """
        dbx = database or self.db
        state = self.state()
        expected = EXPECTED_SATISFACTION.get(action, EXPECTED_SATISFACTION["REPLY"])
        v = sum(state[d] * expected.get(d, 0.0) for d in DIMS)
        r = sum(state[d] * float(satisfaction.get(d, 0.0)) for d in DIMS)
        rpe = round(r - v, 4)
        self.update_rpe(rpe, action)
        log_event("rpe", action=action, rpe=rpe, expected=round(v, 4),
                  reward=round(r, 4), source="self_report",
                  msg=f"RPE（自我满意度）：{action} 期望 {round(v, 3)} → 实际"
                      f" {round(r, 3)}（RPE={rpe}）")
        return {"rpe": rpe, "expected": round(v, 4), "reward": round(r, 4),
                "source": "self_report"}

    def update_rpe(self, rpe: float, action: str) -> None:
        conn = self.db.conn()
        state = self.state()
        if rpe > RPE_REINFORCE:
            state["reinforced"] = state["reinforced"][-19:] + [action]
        if rpe < RPE_DANGER:
            state["danger_paths"] = state["danger_paths"][-19:] + [action]
        conn.execute(
            "UPDATE drive_state SET reinforced=?, danger_paths=?, updated_at=? WHERE id=1",
            (json.dumps(state["reinforced"], ensure_ascii=False),
             json.dumps(state["danger_paths"], ensure_ascii=False), _now()),
        )
        conn.commit()
