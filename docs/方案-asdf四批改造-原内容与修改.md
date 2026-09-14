# 方案 · asdf.md 四批改造（原内容与修改对照）

> 项目：mind-service（她）｜来源：桌面 `asdf.md`（技术方案讨论整合版）
> 顺序：① 记忆库 ② 插话 ③ 认知网络生长 ④ 策略融合
> 交付：全量回归 **353 全绿**（新增 45 用例）｜归档 126 文件 / 19424 行
> 说明（用户口径）：方案文档不再送桌面，本文件留在工作区 `docs/`。

---

## 批 1 · 记忆库为什么是空的

### 原内容（诊断，已核实）

```python
# app/memory/recall.py —— 只查这两张表，不查 conversations
eps = conn.execute("SELECT ... FROM episodic_memories WHERE archived=0").fetchall()
sems = conn.execute("SELECT ... FROM semantic_memories WHERE archived=0").fetchall()
```

`add_semantic()` 只在学习闭环和手动 API 触发，`add_episodic()` 只有手动 API →
普通对话两个入口都不写 → 检索永远空 → 主动系统"来源证明"必失败、认知网络没原料。

### 修改后

```python
# app/memory/store.py（新增）
TURN_DEDUPE_SECONDS = 60

def remember_turn(self, user_text, reply, topic=None, emotion=None,
                  intensity=None, is_degraded=0, importance=None) -> int | None:
    """每轮对话写一条情景记忆（对话摘要）——方案 B：写入侧补齐，recall 不变。
    - 降级轮回声不写（占位文本不是记忆）
    - 60 秒内同一句用户话不重复写（重生成/重试防重）
    - importance：碎片 0.35 / 普通 0.5 / 深轮 0.75
    """
```

```python
# app/memory/recall.py —— 扫描上限（防记忆增长后全表）
RECALL_SCAN_LIMIT = 500
eps = conn.execute("SELECT ... FROM episodic_memories WHERE archived=0"
                   " ORDER BY id DESC LIMIT ?", (RECALL_SCAN_LIMIT,)).fetchall()
```

```python
# app/api.py _chat_core（回复落库之后）
store.remember_turn(req.message, reply, topic=new_topic,
                    emotion=emo.get("emotion_cn"), intensity=emo.get("intensity"),
                    is_degraded=is_degraded)
```

**修改点**：写入侧补齐（方案 B，doc 推荐）；conversations 不参与检索；顺带修了 `recall._tokens`
里混入 ASCII 引号导致的隐式字符串拼接（SyntaxWarning）。

---

## 批 2 · 对话中插话 + 消费才清空

### 原内容

```python
            if last_dt and (now - last_dt).total_seconds() < grace:
                summary["skipped"] = "用户正在对话中，跳过本次心跳"
                return summary
        ...
        if notify_ts:
            ...
            if 0 <= age < 3600:
                candidates.append({"type": "incubation", ...})
            set_setting("unread_notify", "", self.db)   # 无论用没用都清
```

### 修改后

```python
            if last_dt and (now - last_dt).total_seconds() < grace:
                # 用户在对话中 → 不走外部主动 9 步链，走"对话中插话"分支
                return await self._interjection_run(now, compose, summary)
        ...
        if notify_ts:
            if 0 <= age < 21600:                     # 6 小时有效
                candidates.append({"type": "incubation", ...})
                set_setting("incubation_pending", notify_ts, self.db)  # 待消费，不清
            else:
                set_setting("unread_notify", "", self.db)              # 过期才清
```

新增 `_interjection_run()`（4 条规则）+ `_interjection_material()` + `_consume_incubation()`：

| 规则 | 实现 |
|---|---|
| 1 频率 | 距上次插话 ≥20 分钟（`last_interjection_at`）；距用户最后一句 ≥180 秒；最近 5 轮内没插过（按 conversations 计数） |
| 2 时机 | 最近一条是 assistant 且已过 ≥60 秒（静默间隙） |
| 3 内容源 | 未浮出的心流念头 → latent_intention → 高困惑边（pred_error ≥0.35） |
| 4 形态 | LLM 现场生成 → selfcheck → cohesion → 发送/影子；成功后 mark_surfaced + 记录插话时刻 |

**修改点**：插话是新增分支（不是去掉 grace，防"从打扰变骚扰"）；消费才清空；
插话同样受降级熔断/静默时段/日预算治理；`summary["interjected"]` 可对账；开关 `settings.interjection_enabled`。

---

## 批 3 · 认知网络生长

### 原内容

```python
def grow_tick(elapsed_seconds, database=None) -> dict:
    """活图 tick：边权重缓慢衰减 + 高困惑边（pred_error>0.5）的邻居联想触发。"""
    conn.execute("UPDATE graph_edges SET weight=MAX(0.05, ROUND(weight*?, 4))", (factor,))
    hot = conn.execute("SELECT ... WHERE pred_error > 0.5 LIMIT 2").fetchall()
    ...  # 只加激活计数：不产生新节点、不产生新边
```

问题：名字叫 growth，实际只有 decay；种子边 0.3 < 阈值 0.5 → 联想永远是空集；
`accumulate/reduce_pred_error` 只动"全图最高那条边"。

### 修改后（三段结构）

```python
HOT_THRESHOLD = 0.35        # 原 0.5：种子边 0.3 永远够不着
GROW_MAX_PER_TICK = 2       # 每 tick 最多长 2 个节点
GROW_NODE_CAP = 500         # 图容量上限
GROW_MATCH_THRESHOLD = 0.5  # jaccard/包含 → 命中已有节点

def grow_tick(...):
    """① 边权重衰减（不变）② 高困惑边邻居联想（阈值降到 0.35）
       ③ 对话驱动生长（新增）：内容词 → 命中加激活 / 没命中长 concept 节点 + related_to 边"""
```

抽词用新的 `recall.content_terms()`：先剔功能字再取 2~4 字子串，避免 bigram 跨界垃圾
（旧法把"紫罗兰这个花的养法"抽成 `兰这/个花/的养`，新法出 `紫罗兰/罗兰/花养`）。

```python
# app/decisions/simulate.py —— pred_error 按边独立
def _topic_edges(topic, database):        # 内容词匹配节点名（concept: 前缀不再稀释 jaccard）
def accumulate_pred_error(database=None, topic=None)   # 命中边 +0.05；无命中回退最高边
def reduce_pred_error(action, database=None, topic=None)
```

**修改点**：生长可见（`stats()` 加 `growth_rate_1h`，UI 状态页显示"本小时生长 +N 节点/+M 边"）；
每 tick 限额 + 容量封顶 + life_log（`graph_growth` 带 new_nodes/new_edges/matched_nodes）；
`audit_log(graph_grow_auto)` 逐条记账。

---

## 批 4 · 策略融合（三个零件装传动轴）

### 原内容

```python
def expression_style(perceived_v, perceived_intensity, self_v, self_a) -> str:
    if perceived_v < -0.4 and self_v >= -0.3: return "concerned_support"
    ...  # 5 个离散枚举，下游只有 params 拿它塞一行 prompt
```

`affect_logic` 是静态规则、`choose_act` 只看决策不看状态 —— 三个零件各自转，没有共享上游。

### 修改后

1. **关系状态量**（加在 `emotion_state`，不新建表）：`attachment 0.5 / security 0.6 / vulnerability 0.3 / defense_activation 0.0`
   - db.py：schema + `_migrate()` 旧库补列；life/state.py：`VALID_DOMAINS` 4 条 + 快照读 + `full_snapshot`
   - emotion/state.py：`update()` 里 `_evolve_relational()`（复用同一个门控 g，用户输入不直接改写）；
     `relational_regression()`（每 tick：security→0.6、vulnerability→0.3、defense×0.98，attachment 不衰减）
   - life/loop.py `_tick()`：追加关系状态回归

2. **5 个连续表达倾向**（`app/decisions/strategy.py`，全 sigmoid 无 if-else）：

```python
openness  = _sigmoid(1.5*(security-0.5) + 1.0*(attachment-0.5) + 0.8*(valence-0.5) - 1.8*defense + 0.2)
initiative= _sigmoid(1.2*(curiosity-0.5) + 1.0*(budget-0.5) + 0.8*(p_self-0.5) + 0.3*(loneliness-0.3) + 0.3)
distance  = _sigmoid(1.8*(0.5-security) + 1.5*defense + 0.6*(arousal-0.5) - 0.8*attachment)
tension   = _sigmoid(2.0*attachment*(1-security) + 0.5*defense + 0.3*vulnerability - 0.6)   # 乘性项
intensity = _sigmoid(1.2*(arousal-0.5) + 1.0*abs(valence-0.5)*2 + 0.8*vulnerability - 0.5*budget + 0.2)
```

3. **打通下游**：
   - `engine._with_tendencies()`：决策结果挂 `expression_tendencies` + `inner_voice`
   - `params.py`：参数包加 `relational_state / expression_tendencies / inner_voice`，
     prompt 块注入 `STATE_AXES_LEGEND`（数值坐标读法）+ 倾向 + 内心戏 + `RHYTHM_LEGEND`（节奏字典）
   - `discourse.choose_act()`：tension>0.7 且 REPLY → CHALLENGE；openness<0.25 → ACKNOWLEDGE
   - `fidelity.strategy_consistency_check()`：状态防御/拉扯却在撒娇 → 判不一致（兜底抓"策略说防御、输出在撒娇"）
   - `cohesion_check(tendencies=...)`：intensity ≥0.7 时跳过"零衔接"缝合（允许情绪性断裂）
   - 开关：`settings.strategy_enabled`

**修改点**：不是新建一套策略模块，而是把已有三个零件接上一根共享传动轴；
用户输入不参与倾向计算（状态驱动，不是话题驱动）——同一句话在不同状态下会得到不同表达。

---

## 刻意不做的事

- 记忆库不把 conversations 纳入检索（doc 方案 A）：流水表长期会拖慢检索，选方案 B。
- 插话不去掉 grace：会从"不打扰"变成"每轮都插"。
- 关系状态量不新建表：emotion_state 已是"她自己的内在状态"，加列后自动进快照/full_snapshot/降级冻结。
- `expression_style`（5 枚举）保留不删：兼容层，新倾向并行提供，避免打断既有测试与下游。

---

# 追加批次 · 批 4 隐患修复（用户复审）

## 核心问题：双轨速度不一致（"主导情绪：悲伤 / 效价 0.077"）

**原内容**

```python
target = min(1.0, intensity / 100)
new_val = round(s[emotion] + (target - s[emotion]) * 0.6, 3)   # 8 维：快跟随、无门控
```

而 valence/arousal 是 g 门控 + ±0.12 限幅的慢跟随 → 8 维冲到"悲伤"，效价还在中性。

**修改后**

```python
MAX_DIM_DELTA = 0.12     # 8 维单次变化上限（与 valence/arousal 同轨）
target = min(1.0, intensity / 100)
blended = s[emotion] + (target - s[emotion]) * 0.6 * g     # 同一个门控
new_val = round(self._limit_delta(s[emotion], blended, MAX_DIM_DELTA), 3)
```

主导情绪判定也修了：

```python
DIM_BASELINE = {"trust": 0.5}      # trust 基线高，天然 0.5 不算"显著"

def _refresh_dominant(self) -> None:
    salience = {k: s[k] - DIM_BASELINE.get(k, 0.0) for k in EMOTIONS}
    top = max(salience, key=salience.get)
    dominant = EMOTION_CN[top] if salience[top] > 0.15 else "平静"
```

（修前：`max(vals)` 直接比原始值 → trust 默认 0.5 常驻"主导"，且 8 维一冲就抢跑。）

## 隐患 1：attachment 演化不看方向

**原内容**：`att += 0.01 * g * (1.0 if intensity >= 40 else 0.0)` —— 用户愤怒 90 也让她依恋 +0.01（越攻击越亲密）。

**修改后（对偶 B）**：正面（perceived_v > 0.2）微升、负面（< −0.2）微降，低强度不动。

## 隐患 2：插话"最近 5 轮"门槛过严

**原内容**：时间 ≥20 分钟 **且** 轮次 ≥5（AND）——用户短回应时永远凑不够 5 句 → 插话永不生效。

**修改后（OR）**：`elapsed_ok or turns >= 5` —— 时间给了空间，或聊够了就给一句；
两者都不满足才跳过（提示"时间没到、也还没聊够 5 轮"）。

## 隐患 3：图可能变成名词堆

**原内容**：新词只在 5 分钟内出现 ≥2 次就长节点，锚点是"碰巧最活跃的节点"。

**修改后**：
- **弱连接不新建**：与已有节点最高相似度 ≥0.3（含包含关系）→ 视为已知概念，只加激活
- **锚点优先来自对话材料**：锚点名字的词要在这段材料里出现；找不到才退回最活跃节点，
  且要求证据更硬（≥3 条消息而非 2 条）
- **新边 pred_error = 0.15**（低于种子边 0.3）：刚听到的概念不该分流 G 对真正困惑边的注意力

## 隐患 4：RHYTHM_LEGEND 只是建议，没有硬约束

**原内容**：`strategy_consistency_check` 只做反向检查（张力高却撒娇）。

**修改后**：新增正向检查，两个方向对称——

```python
def rhythm_consistency_check(reply, tendencies) -> list[str]:
    """tension ≥0.7 且 intensity ≥0.7（最拉扯）→ 回复里必须出现省略号/破折号，
    或整句不收尾（半截话）；否则判"节奏未达标"。"""
```

api 的 `_hook_fidelity` 里：`if needs_regeneration(judge) or rhythm_issues:` → **强制重生成一次**，
并在修正指令里追加"[节奏修正] 允许说出半句就停，不要把它说圆"。

## 本批测试

- 新增 `tests/test_emotion_hidden_fixes.py`（16 用例）：双轨对齐 3 / attachment 方向 3 /
  插话 OR 3 / 生长质量闸 3 / 节奏硬约束 4
- 调整被新语义影响的旧断言：`test_emotion`（跟随速度与 modulation 改为直接置值测函数）、
  `test_interjection`（AND→OR 两条）、`test_graph_growth`（无锚点需 3 条消息）
- 全量回归 **373 全绿**；档案重建 130 文件 / 20246 行

---

# 追加批次 · 二次复审（隐患 A/B/C + 三条观察）

## 隐患 A：中性输入时 8 维不下降

**原内容**

```python
d = detected or detect(text)
if d["emotion"] is None:
    ...
    return {...}     # 直接返回，不调 update() → 8 维停在原地（"她已经不难过了，UI 还显示悲伤"）
```

**修改后**

```python
if d["emotion"] is None:
    self._neutral_regress()      # 8 维 ×(1−DECAY_RATE) 向 0 + valence/arousal 按 β 向基线
    s = self.state()
```

新增 `_neutral_regress()`：与自身动力学的 β 项对称——valence 一直有锚点，8 维过去没有。

## 隐患 B：重生成后不再跑正向校验

**修改后**（`api._hook_fidelity`）：重生成后重跑 `rhythm_consistency_check` 与
`strategy_consistency_check`；仍不合格 → 记 `fidelity.rhythm_unresolved = true` /
`strategy_unresolved = true`，**不无限重试**（防生成死循环）。这些字段随 fidelity 事件自动进日志，
"重生成也没救回来"的频率可统计，便于后续调阈值。

## 隐患 C：attachment 方向吃感知层滞后

**修改后**：`_evolve_relational(..., raw_v=valence)` —— 方向取**当前轮原始 valence**，
不用感知层的 0.3 惯性混合值（感知层保留惯性是对的，但依恋方向不该滞后 1~2 轮）；
幅度仍是 ±0.01×g。

## 观察 1：插话阈值可能偏小

不做行为改动，改为**可观测**：`/v1/health/report` 增加 `metrics`
（`interjection_24h` / `proactive_24h` / `graph_grown_1h`），UI 体检卡片显示一行。
跑几天看 `interjection_24h`，再决定 20 分钟是否调成 30/60。

## 观察 2：`_in_material_anchor` 是 O(N×M)

当前规模不构成瓶颈，已在函数 docstring 里写明成本与优化路径
（图到顶时换 bigram → 节点名倒排索引）。

## 观察 3：慢跟随让"平静"看起来像没反应

采纳"更稳妥"的第一条：**UI 双轨并排显示**——

```
她自己的情绪：平静　效价 -0.055 / 唤醒 0.47
她感知到的对方：悲伤（强度 90）　感知效价 -0.42 / 唤醒 0.3
两轨分离：左边是她的体验，右边是她观察到的你；她不被你的情绪覆盖
```

`/v1/emotion` 相应新增 `perceived`（含最近一条用户消息的情绪标签与强度）与 `self` 两个字段。

## 档案门禁加标记

`tests/test_archive_freshness.py` 标记为 `@pytest.mark.archival`（标记在 `tests/conftest.py` 注册）：

- 默认照跑（规则强制）
- 迭代中可用 `pytest -m "not archival"` 临时跳过
- 实测：`-m "not archival"` 精确排除 3 个门禁用例，`-m "archival"` 只选集它们

## 本批测试

新增 7 个用例（中性回归 3 / attachment 用原始 valence 1 / rhythm_unresolved 1 / 体检指标 2），
全量回归 **380 全绿**；档案重建 130 文件 / 20550 行。

---

# 追加批次 · 实地诊断（查 1~查 6）后的六项修复

## 诊断结论（只读连活库 + 扫 life.log）

- **查 3/查 4 的 SQL 查错了地方**：`life_log` 表只有 tick 行（156 行），
  silent_planning / heartbeat / graph_growth / interjection 全在 `data/logs/life.log`
  （37 MB / 30330 条事件）。按文件统计：silent_planning 1180、graph_growth 33、
  heartbeat 41、interjection 5、memory_turn 85、drives_decay 70、tool_permission 332。
- 查 1：`graph_grow_auto` 13 条（确实在长），但新节点名有碎片（`份文件`、`没想`）。
- 查 5：`reinforced/danger_paths` 全空 → `DriveSystem.observe()` 从未被主链路调用。
- 查 6：`working_memory` 空 → `set_working()` 从未被调用。
- 查 4：静默规划的 latent_intentions **每条都指向种子边** 自我→存在。
- 额外：`cohesion_fix` 2034 条（每轮都在硬缝合）。

## Fix 1 · 消灭图节点碎片

```python
# 原：枚举内容串的所有 2~4 字子串 → "身份文件" 产出 "份文件"
def content_terms(text, min_len=2, max_len=4): ...所有子串...

# 改：两段式——bigram 只当"出现证据"，节点名一律取整段内容串（≤6 字）；
#     短词与长词证据相同时丢长词（"紫罗兰搬" ⊃ "紫罗兰" → 只留"紫罗兰"）
def _candidate_concepts(texts): ...
```

`recall.content_terms` 也改为整段单位（超长段才退化为 bigram），并给功能字表补
`聊/请/帮/让/给/搞/弄/找/拿/试/没/删/别/再/挺/蛮`。

## Fix 2 · RPE 回路接通

`DriveSystem.observe_turn(action, satisfaction)`：V(s)=Σ驱动×标准预期（`EXPECTED_SATISFACTION`），
R(s′)=Σ驱动×本轮实际满足（api 按规则估：连贯/称职/好奇/高效/被接受五维），
RPE=R−V → 强化路径 / 危险路径记账 + `rpe` 事件。`_chat_core` 收尾调用。

## Fix 3 · 工作记忆 4 槽接通

`MemoryStore.refresh_working_context(topic, goal, mood, pending)`：槽位固定语义
**1 话题 / 2 目标 / 3 情绪 / 4 未完结**，空值清槽，每轮刷新（不会撑爆也不会轮转丢失）。

## Fix 4 · 静默规划不再只盯种子边

`planning.top_pe_edges(prefer_recent=True)`：优先用 `simulate._topic_edges` 匹配
"最近 5 分钟对话相关"的边，匹配不到才退回全图最高 pred_error 的边。

## Fix 5 · 废除工程硬拼（cohesion 默认只检测不修改）

`cohesion_check(..., rewrite=None)`：默认 `settings.cohesion_rewrite_enabled = False`
→ **只报问题、一个字都不改**（唯一保留的是孤立引号剥除这个渲染级安全动作）；
置 True 恢复旧的插词/改标点行为。另加 `cohesion_regen_enabled`（默认 False）：
打开后零衔接问题会推给裁判触发重生成。

## Fix 6 · 插话阈值

不改行为（按"先观察"）：`/v1/health/report` 的 `metrics.interjection_24h` 已可读，
跑几天再定 20 → 30/60。

## 本批测试

新增 `tests/test_live_fixes.py`（15 用例）+ 改写 `test_discourse.py` 的 cohesion 用例
（检测模式 / 改写模式 / 50 轮不改写）。全量回归 **397 全绿**；档案 133 文件 / 21255 行。

---

# 追加批次 · 输出端接通（关键路径）

## Fix 1+2 · latent_intentions 与 working_memory 进 params（总闸）

**原内容**：`build_generation_params` 只读 budget/情绪/话语流/倾向；静默规划产物躺在
`system_settings.latent_intentions`、工作记忆躺在 `working_memory` 表——**LLM 看不到**。
输入端修好了，出口还是断的（与 RPE 同类）。

**修改后**

```python
# params.py：进参数包
"latent_intentions": [_compact_latent(x) for x in (state.get("latent_intentions") or [])][-3:],
"working_memory": [{"slot":…, "type":…, "content":…} for w in (state.get("working_memory") or [])],

# params.py：进 prompt（真正被看到的地方）
[后台念头] 这些是你在没对话时自己转过的念头，话题自然相关时可以提一句，不相关就别硬提：
- 你静默时琢磨的：搬家（observe_edge）
[你手上正拿着的事（工作记忆 4 槽）]
- 话题：搬家
- 目标：写完方案
```

`life/state.py`：`update_from_db()` 读 4 槽进快照（`working_memory`）、初始默认值补 key、
`full_snapshot()` 加 working_memory 段（日志可对账）。

## Fix 3 · 孵化阈值对新边过严

新边 PE 0.15 → 最优候选 G = −0.50×0.15+0.03 = **−0.045**，旧阈值 −0.05 过不去 →
刚长出来的概念永远孵化不了。改 `INCUBATE_G = -0.03`（种子边 PE≈0.44 → G≈−0.19 照旧稳过）。

## Fix 4 · 伪 RPE 的定性（自我记账，不参与决策）

`observe_turn` 的 V 与 R 同源 → 会形成"系统给自己打分"的闭环。定性与留痕：
- docstring 明确 **"自我满意度记账，不是决策依据"**
- 事件加 `source="self_report"`
- 决策的风险项只走 `action_outcomes`（用户反馈 `/v1/decision/outcome` 写入）——
  新增用例断言：RPE 记成危险路径后 `est_risk` **不受影响**，而用户 rejected 反馈才推高风险

## Fix 5 · 纯问句的"被问的事"兜底

`你知道你叫什么吗` 切完一个内容词都不剩 → "名字"这条线永远不入图（用户反复问 = 他在意）。
新增 `QUESTION_OBJECT_PATTERNS`（叫什么→名字 / 是谁→身份 / 几点→时间 / 多少钱→价格 /
为什么→原因），**只在内容词全空时启用**；功能字表补 `叫`（"底叫"这类黏连消失）。

## 本批测试

`tests/test_live_fixes.py` 扩到 28 用例（+13：params 注入 3 / 孵化阈值 2 / RPE 定性 3 /
问句兜底 5）。全量回归 **410 全绿**；档案 133 文件 / 21543 行。




