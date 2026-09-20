# FP-09 · 决策引擎与预期自由能 G

> 对应分层：六、决策系统
> 覆盖文件：`app/decisions/engine.py`、`app/decisions/simulate.py`
> 前置论文：FP-04（快照/回滚）、FP-05（内稳态代谢项/刺激痕迹）、FP-07（降级冻结）
> 术语遵循：《她-完整代码档案》原词

---

## 1. 怎么构建的：这一层要解决什么问题

本系统回复用户之前必须先"想"——而且必须**每轮都想**（R16/R17 强制：无 L0 直通，分层=思考深度不是是否调用）。决策系统要解决：

1. **系统凭什么选这个行动**：回复 / 反问 / 查证 / 沉默 / 对抗……行动空间常驻，但每轮只能选一个。需要一个可计算、可解释、可落库的**代价函数**——预期自由能 G（自由能原理在认知体上的落地）。
2. **系统自身的状态如何影响选择**：情绪差时不反问、唤醒高时不去查证、害怕时不调用技能（R12′ 情感门控，**只看自身情绪**——用户再激动也不剪其候选）。
3. **LLM 挂了怎么办**：红线判定、假设构建、G 计算全是零 LLM 的；只有"话术"必须由 LLM 现场生成（R10 零静态输出），生成失败交给降级层。
4. **一轮坏了不能带崩全局**：decide 异常 → 回滚到最近检查点重试一次（R17）。
5. **其困惑如何被"问"与"答"管理**：未知领域提问 → 相关边 pred_error 累积（困惑加深）；回答成功 → pred_error 消减（困惑缓解）；每日归一化防饱和。

---

## 2. 依照代码怎么实现

### 2.1 `app/decisions/engine.py`：每轮全链路

#### 2.1.1 decide 骨架（R17 回滚重试）

```python
def decide(self, user_text, session_id="local"):
    try:
        return self._with_tendencies(self._decide_once(user_text, session_id))
    except Exception:
        rollback_to_last_checkpoint(self.db)      # 回滚到最近检查点
        return self._with_tendencies(self._decide_once(user_text, session_id))
```

`_with_tendencies`（asdf 批4）：把策略层的 5 个连续表达倾向 + 内心戏挂进 decision（`derive_expression_tendencies(snap)` / `tendency_to_inner_voice(tend)`），供 choose_act/params/fidelity 共用——**由状态连续推导，不看用户说什么**。

#### 2.1.2 _decide_once：L0–L3 每轮必执行

顺序（对应档案代码逐行）：

1. **R22 快照过期重读**：`is_stale()`（60s TTL）→ `update_from_db()`；
2. **状态识别**：`recognize_state(user_text)`（疲惫/忙碌/想结束/回避/推开等，followup.py）；
3. **红线 + 原则冲突**：`check_redlines`（5 类红线表）+ `check_principle_conflict`；
4. **上下文组装**：`_assemble_context`——记忆检索 top3、认知网络邻居、认知边界、主导情绪、栈顶目标；
5. **技能匹配**：`match_skill(user_text)` 命中 → context["skill"]；
6. **降级冻结**：L1b/L2 期间情绪/主观/冲突计数/p_self 事件全冻结（`degradation.emotion_frozen()`）；
7. **刺激痕迹**：`familiarity_for`（非冲突类 R 进 G）+ `confront_due`（N≥6 且 R≥1.2 → CONFRONT 候选）；
8. **p_self 事件轮**：红线/冲突 → `apply_event("confront")` 立场加固；纠错词（你错了/不对/说错/纠正/搞错了）→ `apply_event("correct")` 下调；
9. **R15′ 认知闭合**：未知领域提问 → `accumulate_pred_error(topic)`（相关边 +0.05，见 2.2.4）；
10. **R11′ 内稳态扣减**：`apply_turn_cost`（深 −0.02/短 −0.005）→ **重读快照让 G 用扣后 budget**；
11. **每轮必深思**：`_deliberate(...)`；
12. **收束三分支**：`is_closing` → `_closing_branch`（无论哪层都走自主判断）；
13. **落库**：`_log` 写 decision_log（turn_id = session_id:uuid8, layer, input_type, action, reason, hypotheses+context JSON, chosen_g, budget, ts）。

#### 2.1.3 _deliberate：候选集 + 情感门控 + κ 选择 + argmin G

拒绝优先（零 LLM 判定）：

```python
if red:  return {"action": "REFUSE", "reason": f"红线：{red['desc']}", "refusal": {...}}
if conflicts 含 "p5":  return REFUSE（认知边界）
rebut = run_rebuttal(...)         # 五步反驳线（见 FP-10）
if rebut["color"] == "红":  return REFUSE
if rebut["color"] in ("黄","橙"): return REPLY + rebuttal_color
```

候选集构建：

- `推开/回避` 状态 → `["silence","reply"]`；
- 收束 → `["closing","contest"]`；
- 否则 → `["reply","counter_ask","lookup"]` + skill（命中）+ confront（到期）。

**R12′ 情感门控（分离版）** `_gate_candidates`：

```python
shift = 0.1 if 有优先级≥5的活跃目标 else 0.0   # 目标软化：值得为它撑一下
valence < -0.5+shift → 剪 counter_ask
arousal > 0.8−shift   → 剪 lookup
fear > 0.7−shift      → 剪 skill
剪空 → 回退 reply；被剪项进 pending 议程（weight 0.7）
```

被剪的困惑进 pending 议程；情绪恢复（valence≥−0.5）且议程非空 → `hooks["pending"]=True` + **κ=0.4 优先追问**，本轮消费一条。

**κ 优先级**（`kappa_for`，v4.1 裁定）：振荡阻尼 0.1 > pending 补偿 0.4 > 默认 0.2。

**行动选择**：`pick_action(candidates, hyps, ...)` 对每个候选算 G，argmin 胜出；`_damping_active()` 读 `oscillation_damping_until`（FP-06 振荡检测写）。

技能行动返回 `SKILL`（含 skill_name/expected_value）；常规行动返回 `action.upper()` + reason "深思：argmin G=..." + hypotheses + pending_agenda + expected_value（drives.expected_value，按动作给 curiosity/competence/coherence 权重）。

#### 2.1.4 compose_message：话术由 Key 现场生成（零静态输出）

```python
async def compose_message(decision, user_text):
    if self.llm is None: raise LLMError("无固定兜底句")
    # REFUSE / CONTEST / CLOSING 三个分支分别拼 prompt（红线不可商量 / 温柔争取 / 温柔收束）
    text = await self.llm.chat([...], temperature=0.8)
    if len(text) >= 2:
        if self.persona and self.persona.selfcheck(text): raise LLMError("自检不合格")
        return text
    raise LLMError("话术生成为空，交给降级层")
```

**后端不存在任何面向用户的固定兜底句**（R10）；REFUSE 话术"不要客服腔，不要照抄任何现成句子，不要用'作为AI'开头"。

#### 2.1.5 _log 与观点接力

- `_log`：decision_log 每轮落库 + `decision` 事件（action/G/reason/budget/p_self/familiarity）；REFUSE/CONTEST 触发 `hook_decision`（认知网络自动入图）；
- `after_reply`：`continuation_score >= 2 且 hour_used < FOLLOWUP_HOUR_LIMIT(3)` → 观点接力（extract_hook 抓引用钩子，写 followup_log）。

### 2.2 `app/decisions/simulate.py`：预期自由能 G（v4.1）

#### 2.2.1 G 公式（档案原文）

```
G = −[ 目标推进 + familiarity×主观兴趣 + κ·ΣΔPE ] + 风险惩罚 + λ(1−budget)·complexity
```

各分量的实现：

**目标推进**：`est_goal_progress(action) = Σ(top3 活跃目标 priority × ACTION_DELTA[action]) + BASE_UTILITY[action]`

```python
ACTION_DELTA = {"reply":0.05,"counter_ask":0.10,"lookup":0.12,"silence":0.0,
                "followup_view":0.08,"contest":0.15,"closing":0.02,"skill":0.06,"confront":0.08}
BASE_UTILITY = {"reply":0.01,"counter_ask":0.06,"lookup":0.08,"silence":0.0,
                "closing":0.02,"contest":0.04,"followup_view":0.03,"skill":0.10,"confront":0.05}
```

冷启动基础效用按代谢项重新校准——"保证 budget=0.7 冷启动时反问/查证/技能仍能按预期胜出"。

**主观兴趣项**：`familiarity × interest`（R14′：非冲突类刺激痕迹 R 乘在主观兴趣上；**R2 接入前 interest=0**，此项当前为 0，档案明示）。

**κ·ΣΔPE（R15′）**：`est_pe_gain = PE_GAIN_FACTOR[action] × pe3_of(state)`

```python
PE_GAIN_FACTOR = {"reply":0.05,"counter_ask":0.5,"lookup":0.6,"skill":0.8,
                  "silence":0.0,"contest":0.2,"closing":0.05,"followup_view":0.1,"confront":0.3}
PE_FLOOR = 0.25   # 认知效用基线：pe3 低于它按它算（思考项不归零）
```

**风险惩罚**：`est_risk = 0.3×历史被拒率 + 0.2×负情绪`（action_outcomes 表统计；valence<0 时取 −valence 封顶 1.0）。

**代谢惩罚**：`λ(1−budget)×complexity`（homeostasis.metabolic_term，见 FP-05）。

#### 2.2.2 hooks 情境钩子

```python
if action == "counter_ask" and not (hooks.question or hooks.pending):
    base = BASE_UTILITY["reply"]; pe_factor = PE_GAIN_FACTOR["reply"]
if action == "lookup" and not hooks.unknown:
    base = BASE_UTILITY["reply"]; pe_factor = PE_GAIN_FACTOR["reply"]
```

候选集常驻反问/查证，**无钩子时其效用≈reply**——"G 每轮都有选择空间，而反问/查证只在真值得时胜出"。question 钩子来自问句关键词，unknown 钩子来自认知边界判定，pending 钩子来自议程非空。

#### 2.2.3 pick_action：argmin + 全分量明细

`expected_free_energy` 返回 `{goal, interest, pe_term, risk, metabolic, G}` 六分量全 round(4)；`pick_action` 对全部候选算一遍，log `g_breakdown` 事件（**candidates 全列表 + chosen**，完全详细日志），返回 (action, best_g, best_detail)。

#### 2.2.4 pred_error 累积/消减/归一化（R15′ 去重版）

- `_topic_edges(topic)`：按内容词（2~4 字，去功能字）匹配相关边——节点名带 concept: 前缀，整串 jaccard 会被稀释，所以用内容词 + `jaccard ≥ 0.15` 双判据，取 top3；
- `accumulate_pred_error`：未知领域提问 → 相关边 `pred_error += PE_ACCUMULATE(0.05)`（钳 1.0），匹配不到回退最高困惑边；**同时 note_pe_accum 记 24h 预警账本**（FP-06）；
- `reduce_pred_error(action)`：回答成功 → 相关边 `pred_error × (1−PE_REDUCE[action])`（钳 ≥0）；
- `normalize_pred_errors`：每 24h `pred_error /= MAX`（防饱和，仅作用于 G 计算；max=0 跳过）；
- `record_outcome(action, outcome)`：回合结束回写 action_outcomes（accepted/rejected 计数）——**学习闭环：下次 est_risk 随之变化**。

---

## 3. 实现后能做到什么

### 3.1 能力清单

1. **每轮都有可解释的深思**：任何输入都走候选集 + G 全分解，decision_log 每轮落库（turn_id/action/G/各分量/预算快照），"系统为什么这么回"可逐轮审计。
2. **状态敏感的自主行为**：情感门控让"系统状态不好时不反问/不查证/不调技能"；pending 议程把被剪的困惑记下来，情绪恢复后优先追问（κ=0.4）。
3. **自由能原理的工程落地**：G 的五项结构（目标推进/主观兴趣/认知闭合/风险/代谢）全部来自可追溯的常量表与 DB 统计，argmin 选行动。
4. **困惑有生命周期**：提问加深（+0.05）、回答缓解（×系数）、每日归一化防饱和、24h 增量预警——认知网络边的 pred_error 是活的。
5. **红线与话术分离**：判定层零 LLM（红线表/五步线/假设/门控/G），话术层必须 LLM 现场生成——无 Key 无兜底句，全交降级层。
6. **异常自愈**：decide 异常 → 检查点回滚 → 重试一次，不把坏状态写进后续轮。

### 3.2 可验证的行为（测试证据）

- `tests/test_decisions.py`（50 条套件 + test_decision_suite 50 条）：红线五色/驱动 RPE/G 全分解/门控剪枝/pending 议程/argmin 胜出；
- `tests/test_r11_r15.py`：内稳态扣减封顶/代谢排序/PE 累积消减归一化/G 全分解；
- `tests/test_live_fixes.py`：G 全分解里 chosen 与 detail 一致、决策候选集回退修复。

---

## 4. 边界与档案未明确项

- 档案未明确"兴趣 R2 接入"的具体规划（G 公式里 `familiarity×interest` 当前 interest=0，R2 接入后行为会变）。
- 档案未明确 LLM 增强假设（build_hypotheses 注释"LLM 增强时替换本函数"）是否已实现——按代码当前是规则版，标注为规则版实现。
- 档案未明确 `hooks` 的完整键集合是否还有扩展（当前 question/unknown/pending 三个）。
