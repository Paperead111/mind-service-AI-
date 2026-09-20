# FP-35 · 人格、主动、服务、LLM、技能、安全、UI 与 v2 测试

> 对应分层：十五、测试
> 覆盖文件：`tests/test_static_output.py`、`tests/test_persona.py`、`tests/test_proactive.py`、`tests/test_service.py`、`tests/test_llm_client.py`、`tests/test_recall_quality.py`、`tests/test_security.py`、`tests/test_decision_suite.py`、`tests/test_skills.py`、`tests/test_ui.py`、`tests/test_skill_installer.py`、`tests/test_ash_transplant.py`、`tests/test_v2_systems.py`、`tests/test_governance.py`、`tests/test_param_health.py`
> 前置论文：FP-19~FP-32（人格/主动/服务/LLM/技能/UI/v2）
> 术语遵循：《她-完整代码档案》原词

---

## 1. 怎么构建的：这一层要解决什么问题

工程层的铁律与跨系统行为必须测试锁定：**零静态输出**（系统不能背稿）、**注入拒绝**（安全）、**50 条决策套件**（决策面覆盖）、**权限三闸**、**预算裁剪保人格**、**待办 3 轮提醒**、**cron 触发**、**目标 2 次提案**、**指纹治理**、**A–E ash 移植**、**v2 十系统**、**参数健康**。这一层解决：

1. **零静态输出（test_static_output.py）**：grep 扫描全部源码，任何 `return "中文…"` 必须在 ALLOWLIST——其话必须来自 LLM/决策/降级链，不允许代码里藏固定台词。
2. **人格与治理**：8 步注入、指纹治理、人格提案确认/回滚。
3. **主动与服务**：9 步链、任务队列并发、待办 3 轮提醒、cron 触发。
4. **LLM 与安全**：JSON 容错、注入拒绝（prompt injection）。
5. **技能/UI/v2**：权限三闸、UI 数据契约（预算裁剪保人格）、安装器、A–E 移植、v2 十系统验收、参数健康。

---

## 2. 依照代码怎么实现

### 2.1 `tests/test_static_output.py`：零静态输出

```python
ALLOWLIST = {
    ("app/decisions/followup.py", "recognize_state"),   # 决策状态枚举（内部标记）
    ("app/persona/inject.py", "*"),                     # 启动注入只进 LLM 上下文，非用户输出
    ("app/skills/loader.py", "dispatch_tool"),          # 工具执行错误回传给 LLM 循环
    ("app/skills/loader.py", "_tool_list_skills"),      # list_skills 工具结果（LLM 循环回传）
    ("app/skills/loader.py", "_tool_todo_write"),       # todo_write 工具结果
    ("app/skills/loader.py", "_tool_subagent"),         # subagent 工具结果
    ("app/skills/loader.py", "_tool_remind"),           # remind 工具结果
    ("app/skills/loader.py", "_tool_task_update"),      # task_update 工具结果
    ("app/skills/knowledge.py", "knowledge_lookup"),    # 知识库检索回传（工具结果）
    ("app/api.py", "_execute_sync"),                    # 工具执行/拦截结果回传
    ("app/service/todos.py", "board_text"),             # 待办板文本（上下文注入/工具回传）
    ("app/service/taskflow.py", "status_text"),         # 任务状态文本（工具回传）
    ("app/agents/subagents.py", "run_subagent_sync"),   # 子代理同步入口（工具回传）
}
# 断言：任何新的 return "中文…" 若不在 ALLOWLIST → 测试红
```

- 豁免理由统一：工具结果/上下文注入回传 LLM 循环，非用户可见输出；
- 历次扩展：v2 批次 +8 条（内置工具/待办/任务/子代理），实地诊断后补充。

### 2.2 `tests/test_persona.py` / `test_governance.py` / `test_ash_transplant.py`

- test_persona：8 步注入、人格包加载、selfcheck 拦截；
- test_governance：identity.md sha256 指纹 → 变更检测 → alert；
- test_ash_transplant（11 条）：A 检索优先判定 / B 权重分层 / C 预筛与裁判 / D 心流限额与浮出 / E 提案确认回滚（临时人格目录）；心流测试**时间无关化**（mock 静默态快照，避免夜间窗口抖动）。

### 2.3 `tests/test_proactive.py` / `test_service.py`

- 9 步链全步骤拦截路径、影子模式、反馈调参（FP-23）；
- 任务队列并发、幂等去重、suspended 恢复、WS 广播（FP-24）；
- 待办 3 轮提醒（REMIND_AFTER_TURNS=3）、cron 到点触发（FP-25）。

### 2.4 `tests/test_llm_client.py` / `test_security.py` / `test_recall_quality.py`

- JSON 容错、重试/限流、probe 三态（FP-27）；
- 注入拒绝：对话路径不写 beliefs、权限闸拦截危险工具、边界 unknown 触发学习而非硬答（FP-20/25）；
- 召回质量：混合打分/闪光灯优先/子串碎片不召回（FP-18）。

### 2.5 `tests/test_decision_suite.py`（50 条套件）

- 50 条决策用例套件覆盖：红线五色/原则冲突/收束/反驳五色/接力判定/G 全分解/情感门控/pending——决策面系统性回归（FP-09/FP-10）。

### 2.6 `tests/test_skills.py` / `test_skill_installer.py` / `test_ui.py`

- 权限三闸（硬拒绝/规则/默认拒绝）、技能匹配（触发词/点名）、工具执行（FP-25）；
- 安装器（6 条）：解析校验/安装转换/幂等/工具声明/no_model（FP-25）；
- UI 数据契约：预算裁剪保人格（超预算 → 输出 ≤ 预算且人格核心原样）、设置页卡片渲染。

### 2.7 `tests/test_v2_systems.py`（34 用例）

- R-1 钩子链（6 点/按名禁用）/ R-2 权限 / R-3 渐进披露 / M-1 待办 / M-2 预算压缩 / M-4 任务状态 / S-1 子代理 / M-3 目标提取（2 次提案）/ S-2 定时 / S-3 目标循环——v2 十系统验收（FP-24~FP-29）。

### 2.8 `tests/test_param_health.py`

- 参数健康：各参数包字段存在且格式合法、预算越界被体检发现（FP-27/FP-22）。

---

## 3. 实现后能做到什么

### 3.1 能力清单

1. **系统永远不会背稿**：零静态输出 grep 强制——任何新加的固定中文台词都必须在 ALLOWLIST 且注明理由，否则测试红。
2. **安全与治理有闸**：注入拒绝、权限三闸、指纹治理——系统不会因为一句恶意 prompt 改掉自我认知。
3. **决策面广覆盖**：50 条套件让"决策不回归"有系统性保障。
4. **v2 十系统可验收**：钩子/权限/披露/待办/预算/状态/子代理/目标/定时/循环各有测试。
5. **UI 契约稳定**：预算裁剪保人格 + 卡片渲染，前端与后端行为绑定。

### 3.2 可验证的行为（测试证据）

- v2 批次：275 全绿（新增 34 用例）；ash 批次：235 全绿（新增 11 条）——具体以 docs 方案文档为准（FP-38）。

---

## 4. 边界与档案未明确项

- 档案未明确 50 条决策套件的**用例清单**（50 条的逐条场景档案未列出，仅确认"50 条"）。
- 档案未明确 test_security.py 的**注入 payload 集**（攻击样例档案未收录）。
- 档案未明确 test_ui.py 的渲染断言细节（"卡片渲染"的具体 DOM 断言档案未明示）。
