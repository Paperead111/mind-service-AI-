# FP-29 · 服务入口、API 与 UI

> 对应分层：十三、LLM 与接线
> 覆盖文件：`app/main.py`、`app/api.py`、`app/ui.py`、`app/static/index.html`
> 前置论文：FP-04（生命循环）、FP-07（降级）、FP-23（心跳）、FP-24（任务/WS）、FP-27（客户端）、FP-28（上下文）
> 术语遵循：《她-完整代码档案》原词

---

## 1. 怎么构建的：这一层要解决什么问题

前面所有层是"零件"，这一层把它们**装成服务**：启动、路由、聊天核心串流水线、前端消费。这一层解决四个问题：

1. **服务启动（lifespan）**：建库、R0 Key 熔断探测、启动生命循环/降级探测/心跳调度/任务队列四大后台。
2. **路由汇流**：`/v1/*` REST（决策明细/情绪/记忆/技能/待办/目标/定时/审计…）+ `/ws` WebSocket 聊天。
3. **聊天核心（_chat_core）**：五层流水线——感知（情绪/话语/边界）→ 深思（决策 G/红线/反驳）→ 上下文（分层加权+检索优先+参数包）→ 生成（LLM/降级）→ 后置（cohesion/fidelity 钩子）→ 落库（对话/记忆/工作记忆/RPE）。
4. **前端（6 标签页 UI）**：聊天/状态/记忆/图/技能/设置，WS 实时收流，决策透明行、降级气泡、双轨情绪显示。

---

## 2. 依照代码怎么实现

### 2.1 `app/main.py`：lifespan 启动

```python
@asynccontextmanager
async def lifespan(app):
    db = Database(DB_PATH); db.connect()
    probe = await llm_client.probe()        # R0：Key 有效 → "ok"；否则熔断降级
    life_loop = LifeLoop(...)
    life_loop.register_hook("learning_scan", ...)
    life_loop.register_hook("flow_journal", ...)        # D 心流日记
    life_loop.register_hook("persona_proposals", ...)   # E 人格提案
    life_loop.register_hook("goal_loop", ...)           # S-3 目标循环
    life_loop.register_hook("cron", ...)                # S-2 定时提醒
    await life_loop.start()
    # 降级探测循环 / 心跳调度 / TaskService worker 一并启动
    yield app
    await life_loop.stop()
```

- R0 Key 熔断：probe 三态（ok/key_invalid/unreachable）决定起始降级层级；
- 全部钩子带 llm_client，每 tick 各自判定（内部各有限额/触发条件）。

### 2.2 `app/api.py`：_chat_core 五层流水线

```python
async def _chat_core(req, db, client, persona, ...) -> (reply, decision):
    # ① 感知：emotion.perceive / discourse.classify_intent / boundary_check / 刺激痕迹
    # ② 深思：decide()（R17 回滚重试）→ 红线 REFUSE / 原则 CONTEST / 收束 / 正常决策
    # ③ 上下文：build_weighted_context（人格/近期/记忆块/参数包/技能名录/摘要）
    #    pre_generate 钩子：recent_context_inject / todos_board_inject /
    #                        goal_proposal_surface / alert_surface
    # ④ 生成：降级判定（main/L1a/L1b/L2）→ client.chat* 或 DegradedSilent 占位回声
    # ⑤ 后置：post_generate 钩子链（cohesion → fidelity）→ stop 钩子
    # ⑥ 落库：log_conversation / remember_turn / refresh_working_context /
    #          observe_turn（RPE 自我记账）→ WS 推送
```

- 工具执行：`_execute_sync(name, args)` 包装——pre_tool_use 钩子非 None 即阻断（返回"（工具被流水线拦截：原因）"），post_tool_use 留痕（结果前 200 字），database 注入 dispatch_tool；
- DegradedSilent：降级时回复占位文本（is_degraded=1 落库，记忆不写）；
- 决策透明：`_decision_public` 把 G 全分解/候选/选择原因随回复一起返回（前端决策行）；
- 端点全景：/v1/chat（REST）/ /ws（WS）/ /v1/decision/outcome（反馈）/ /v1/emotion / /v1/memory/* / /v1/graph / /v1/skills/* / /v1/todos / /v1/tasks / /v1/goals/* / /v1/cron / /v1/audit / /v1/health/report / /v1/settings / /v1/persona / /v1/beliefs / /v1/persona/proposals。

### 2.3 `app/ui.py` 与 `app/static/index.html`：6 标签页 UI

- 标签页：**聊天 / 状态 / 记忆 / 图 / 技能 / 设置**；
- 聊天页：WS 收流、决策透明行（G 全分解/行动/理由）、降级气泡（"系统现在降级了"）、双轨情绪（系统自身的情绪 vs 系统感知到的对方，见 FP-12/二次复审观察 3）；
- 状态页：能量/预算/连接可靠性/孤独/疲劳光谱/本小时图生长（growth_rate_1h）；
- 设置页：人格包信息/人格经验提案卡片（确认/拒绝/回滚）/信念锚点卡片/主动对话参数；
- 体检卡片：每日体检 6 项结果 + metrics 行（interjection_24h/proactive_24h/graph_grown_1h）。

---

## 3. 实现后能做到什么

### 3.1 能力清单

1. **一键启动全套**：lifespan 自动建库/探测 Key/启动四大后台（生命/降级/心跳/任务），Key 无效也不白屏——自动降级可聊。
2. **聊天核心五层闭环**：每轮完整走感知→深思→上下文→生成→后置→落库，任何一层失败都有降级兜底。
3. **钩子化扩展**：R-1 六个钩子点（user_prompt_submit/pre_generate/post_generate/pre_tool_use/post_tool_use/stop）让新能力（待办/目标/提醒/保真）插拔式接入，`pipeline_hooks_disabled` 按名禁用。
4. **全量 REST + WS**：决策明细/情绪/记忆/图/技能/待办/目标/定时/审计/健康全可查；前端 6 标签页实时消费。
5. **决策透明**：UI 显示 G 全分解与选择原因——"系统为什么这么回"当场可查。

### 3.2 可验证的行为（测试证据）

- `tests/test_acceptance.py`：R0 Key 探测三态/验收时移/回滚；
- `tests/test_ui.py`：UI 数据契约/预算裁剪保人格；
- `tests/test_v2_systems.py`（34 用例）：R-1 钩子链/M-1 待办注入/M-3 目标提案浮现/S-2/S-3 提醒浮现；
- `tests/test_static_output.py`：零静态输出（注入与回传豁免清单）；
- 实地诊断：diag_live_checks.py 读活库各表（见 FP-37）。

---

## 4. 边界与档案未明确项

- 档案未明确 WS 聊天的**消息协议格式**（前端 WS 帧结构档案未逐条列出）。
- 档案未明确 /v1/chat 的 REST 与 WS 双通道的**同步策略**（REST 请求是否也推 WS，档案未明示）。
- 档案未明确 6 标签页的**图页面渲染方式**（图谱可视化的具体实现（Canvas/SVG/库），档案未明示）。
