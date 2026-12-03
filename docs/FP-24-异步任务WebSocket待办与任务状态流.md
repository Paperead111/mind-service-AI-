# FP-24 · 异步任务、WebSocket、待办与任务状态流

> 对应分层：十二、服务与技能
> 覆盖文件：`app/service/tasks.py`、`app/service/ws.py`、`app/service/todos.py`、`app/service/taskflow.py`
> 前置论文：FP-02（todos/task_runs 表）、FP-07（降级 suspended）、FP-29（WS 路由接线）
> 术语遵循：《她-完整代码档案》原词

---

## 1. 怎么构建的：这一层要解决什么问题

本系统要有**并发与持续服务**能力，但不能阻塞聊天主链路。这一层解决四个问题：

1. **异步任务**：慢操作（学习/检索/长任务）进有界队列、2 个 worker 消费；同一任务幂等去重；降级 → suspended，恢复续传，24 小时未完成淘汰。
2. **WebSocket 推送**：聊天与任务进度经 WSManager 实时推给前端（心跳/任务完成/主动消息），断线清理。
3. **待办板（M-1）**：增/完/删/整板替换；满 3 轮未动的待办进入提醒计数（REMIND_AFTER_TURNS=3），由 pre_generate 钩子注入上下文。
4. **任务状态流（M-4）**：started → in_progress → completed / failed，跨轮持久在 task_runs 表，UI 可见。

---

## 2. 依照代码怎么实现

### 2.1 `app/service/tasks.py`

```python
class TaskService:
    def __init__(self, max_workers=2, queue_size=...): ...
    def submit(self, task_id, fn, *args, **kwargs) -> TaskHandle
    # 幂等去重：同名 task_id 在队列/运行中 → 不重复提交
    # 有界队列：队列满 → 拒绝并返回提示
    # 降级：connection_reliability 低 → 任务标 suspended，恢复后续传
    # 淘汰：24 小时未完成（age > 24h）→ 移除并留痕
```

- worker 循环消费队列，异常不杀死 worker（捕获 + 记日志）；
- 与 chat 链路解耦：`_chat_core` 不等待任务结果。

### 2.2 `app/service/ws.py`

```python
class WSManager:
    async def connect(ws)        # 登记连接
    async def disconnect(ws)     # 清理
    async def broadcast(payload) # 推给所有在线连接（心跳/进度/主动消息）
    async def send_to(session_id, payload)  # 按会话推送
```

- api.py 的 `/ws` 路由注册 manager；降级回声、决策明细、主动消息都经 WS 推；
- 前端 index.html 用 WS 收聊天流（见 FP-29）。

### 2.3 `app/service/todos.py`（M-1 待办板）

```python
REMIND_AFTER_TURNS = 3

def add_todo(content, db)          # INSERT todos（status=pending）
def complete_todo(todo_id, db)     # status=completed + completed_at
def delete_todo(todo_id, db)
def board_text(db) -> str          # 待办板文本（注入上下文/工具回传）
def remind_due(db) -> list         # 满 3 轮未动 → 提醒计数
```

- 表：`todos`（id/content/status/session_id/created_at/completed_at）；
- 主链路：`todos_board_inject` 是 pre_generate 钩子（见 FP-29），每轮把待办板织进上下文；
- 内置工具 `todo_write`（见 FP-25）让 LLM 能自己维护待办。

### 2.4 `app/service/taskflow.py`（M-4 任务状态流）

```python
STATUSES = ("started", "in_progress", "completed", "failed")

def start_task(task, db)            # INSERT task_runs(status='started')
def update_task(task, status, note, db)  # 状态迁移 + note
def status_text(db) -> str          # 任务状态文本（工具回传）
```

- 表：`task_runs`（id/task/status/note/session_id/started_at/updated_at）；
- 内置工具 `task_update` 让 LLM 汇报任务进度；跨轮持久（会话结束仍在）。

---

## 3. 实现后能做到什么

### 3.1 能力清单

1. **聊天不被慢操作卡死**：异步任务有界队列 + 2 worker，降级挂起/恢复续传/24h 淘汰，任务异常不杀 worker。
2. **实时推送**：WSManager 广播心跳/进度/主动消息，前端聊天页实时收流。
3. **待办板常驻上下文**：每轮 pre_generate 注入待办板；满 3 轮未动自动提醒；LLM 可经 todo_write 工具自维护。
4. **任务状态跨轮持久**：started/in_progress/completed/failed 全在 task_runs，UI/体检可查。

### 3.2 可验证的行为（测试证据）

- `tests/test_service.py`：任务队列并发/幂等去重/suspended 恢复/WS 广播；
- `tests/test_v2_systems.py`（34 用例）：M-1 待办板/REMIND_AFTER_TURNS/M-4 状态流；
- `tests/test_ui.py`：待办卡片渲染；
- `tests/test_static_output.py`：ALLOWLIST 含 board_text/status_text（工具回传豁免）。

---

## 4. 边界与档案未明确项

- 档案未明确任务队列的**队列上限数值**（"有界队列"的容量值档案未列出）。
- 档案未明确 WSManager 的心跳推送频率（WS 消息节流策略档案未明示）。
- 档案未明确 REMIND_AFTER_TURNS=3 的提醒文案（提醒内容模板在代码，档案未收录）。
