# FP-02・SQLite 持久化与全量 Schema

> 对应分层：二、地基
> 覆盖文件：
> `app/db.py`
> 前置论文：无（地基层第一篇，为全部模块提供持久化底座）



***

## 1. 怎么构建的：这一层要解决什么问题

一个需要**跨进程、跨重启、跨会话长期存活**的认知体：对话历史、情绪状态、记忆、人格提案、目标、主动对话记录、降级状态都必须有唯一权威的落盘位置。构建 db.py 要回答四个问题：



1. **谁是无状态谁是有状态**：LLM 是无状态的，每次调用都要把 "系统是谁、系统记得什么、系统此刻什么状态" 拼进提示词；这些状态必须能从一处取回 ——`app/db.py` 被全部模块 import，是唯一的持久化状态源。

2. **如何保证 60 秒生命循环不被磁盘写拖慢**：R1 要求每 60 秒一个 tick 写全量状态快照，若每次写都 fsync 到磁盘，循环会被拖成秒级阻塞。解决方向是 SQLite WAL + `synchronous=NORMAL`。

3. **老库如何平滑升级**：系统经过多批次重构（R0–R24、ash A–E、v2 十系统），表结构一直在变，不能要求用户删库重来，需要幂等迁移。

4. **冷启动时认知网络不能是空的**：静默规划要取 "最高困惑边" 作为思考原料，若空库没有任何边，前几小时 latent\_intention 永远为空 —— 所以需要种子数据。

档案里 `app/db.py` 的文件头注释给出了两条实现原则：**每线程一个连接**（本机单用户、读写量小、同步调用即可）；**记忆相关表永不删除**（不提供 DELETE，废弃只标 `archived`）。这两条决定了整个数据层的构建基调。



***

## 2. 依照代码怎么实现

### 2.1 数据库文件与路径



```
from app.config import DB\\\_PATH

class Database:

\&#x20;   def \\\_\\\_init\\\_\\\_(self, path=None):

\&#x20;       self.path = Path(path) if path is not None else DB\\\_PATH

\&#x20;       self.path.parent.mkdir(parents=True, exist\\\_ok=True)

\&#x20;       self.\\\_local = threading.local()
```



* 默认库文件是 `data/mind.db`（由 `app/config.py` 的 `DB_PATH = DATA_DIR / "mind.db"` 定义）。

* `threading.local()` 保证**每线程独立连接**：FastAPI 的异步线程池、生命循环、任务队列各拿各的连接，互不串用。

### 2.2 连接级 PRAGMA 固化（R0 验收 #2）



```
def conn(self) -> sqlite3.Connection:

\&#x20;   if not hasattr(self.\\\_local, "conn"):

\&#x20;       conn = sqlite3.connect(str(self.path), timeout=10)

\&#x20;       conn.row\\\_factory = sqlite3.Row

\&#x20;       conn.execute("PRAGMA journal\\\_mode=WAL")

\&#x20;       conn.execute("PRAGMA foreign\\\_keys=ON")

\&#x20;       conn.execute("PRAGMA synchronous=NORMAL")      # R0 启动硬化

\&#x20;       conn.execute("PRAGMA wal\\\_autocheckpoint=1000")

\&#x20;       self.\\\_local.conn = conn

\&#x20;       self.init\\\_schema()

\&#x20;   return self.\\\_local.conn
```

四个 PRAGMA 各有明确目的，档案注释写得很清楚：



| PRAGMA               | 值        | 目的                                                    |
| -------------------- | -------- | ----------------------------------------------------- |
| `journal_mode`       | `WAL`    | 读写不互斥，写事务不阻塞生命循环的读快照                                  |
| `foreign_keys`       | `ON`     | 外键约束生效（本 Schema 用 CHECK 约束为主，开启是防御性）                  |
| `synchronous`        | `NORMAL` | **防 60s tick 被磁盘 fsync 拖长**：WAL 模式下 NORMAL 已保证不丢已提交事务 |
| `wal_autocheckpoint` | `1000`   | WAL 文件积累 1000 页自动 checkpoint，防 WAL 无限膨胀               |

首次取连接即 `init_schema()`，并把当前 PRAGMA 状态打到启动日志（验收 #2 要求可见）。

### 2.3 全量 SCHEMA：40+ 张表的分层结构

`SCHEMA` 是一个大字符串，`executescript` 一次执行，全部 `CREATE TABLE IF NOT EXISTS`。按档案内容可分为五个批次：

**第一批（原生核心）**：



* `conversations`：对话流水表（session\_id/role/content/emotion/intensity/topic/ts），这是最底层的 "系统说过的每一句话"。

* `episodic_memories` / `semantic_memories` / `emotional_memories` / `working_memory` / `memory_index`：四层记忆 + 记忆索引。`working_memory` 用 `CHECK (slot BETWEEN 1 AND 4)` 锁定 4 槽容量。

* `decision_log`：每轮决策的落库（layer/input\_type/action/reason/hypotheses/chosen\_g）。

* `drive_state`：五维驱动向量 + 强化 / 危险路径（`CHECK (id = 1)` 单行）。

* `goals` / `feedback` / `followup_log` / `action_outcomes` / `intention_patterns`：目标、反馈、观点接力、行动结果、意图模式。

* `triggers` / `proactive_sent` / `shadow_log` / `proactive_deferred`：主动对话的触发器置信度与发送 / 影子 / 延迟三张记录表。

* `system_settings`：**键值对总闸**—— 静默规划产物、待办议程、话语轨迹、主观状态等小状态全存这里（档案注释：latent/pending/trail 走 system\_settings 独立槽位，不挤占 4 槽工作记忆）。

* `graph_nodes` / `graph_edges`：存在图谱（节点名 UNIQUE，边 (src,dst,relation) UNIQUE）。

* `boundaries` / `learn_queue` / `audit_log`：认知边界、学习队列、审计日志。

* `emotion_state`：单行情绪状态（8 维 + valence/arousal + 感知字段 + 关系状态量）。

* `tasks`：异步任务（id 用 TEXT 主键，dedupe\_key 去重）。

* `beliefs`：信念锚点（version/supersedes 版本链）。

**第二批（R0–R24 重构新增）**：



* `life_log`：**每 tick 一行**的全量状态日志（tick/event/detail/ts，带 `idx_life_log_ts` 索引）。

* `capability_usage`：能力计数表（count）。

* `homeostatic_state`：内稳态单行（budget 默认 0.7）。

* `self_model`：自我模型单行（p\_self 默认 0.85、velocity、recovery\_fade）。

* `repetition_trace`：刺激痕迹表（rtype+pattern 联合主键，count/last\_at/r）。

* `state_checkpoint`：检查点（环形 100 行的落点）。

* `life_log_archive`：归档表（day/summary）。

**第三批（ash A–E）**：`conversation_summary`（滚动摘要）、`thoughts`（心流日记念头）、`personality_proposals`（人格经验提案）。

**第四批（v2 十系统）**：`todos`（待办板）、`task_runs`（任务状态流）、`goal_proposals`（目标提案，occurrences 计数）、`scheduled_tasks`（定时任务，fire\_at 驱动）。

### 2.4 `_migrate()`：幂等补列，老库平滑升级



```
def \\\_migrate(self) -> None:

\&#x20;   conn = self.conn()

\&#x20;   cols = {r\\\["name"] for r in conn.execute("PRAGMA table\\\_info(graph\\\_edges)")}

\&#x20;   if "pred\\\_error" not in cols:

\&#x20;       conn.execute("ALTER TABLE graph\\\_edges ADD COLUMN pred\\\_error REAL NOT NULL DEFAULT 0.0")

\&#x20;   # ... 同法处理 conversations.is\\\_degraded / tasks.partial\\\_context /

\&#x20;   #     decision\\\_log.budget / emotion\\\_state.user\\\_perceived\\\_valence、arousal /

\&#x20;   #     emotion\\\_state 关系量 4 列（attachment 0.5 / security 0.6 /

\&#x20;   #     vulnerability 0.3 / defense\\\_activation 0.0）
```

机制要点：



* 用 `PRAGMA table_info(表名)` 探测当前列集合，**缺哪列补哪列**，重复执行不会报错（幂等）。

* 补列都带默认值，老行自动获得合理初值 —— 例如情绪分离新增的 `user_perceived_valence` 默认 0.0、`user_perceived_arousal` 默认 0.4；关系状态量 `attachment=0.5 / security=0.6 / vulnerability=0.3 / defense_activation=0.0`。

* 新建表由 `executescript` 的 IF NOT EXISTS 天然覆盖，不需要走 migrate。

### 2.5 `_seed()`：冷启动种子（R0 核心）

种子分三块：



1. **认知网络最小边**（最关键）：



```
INSERT OR IGNORE INTO graph\\\_nodes ... VALUES ('concept','自我',...)

INSERT OR IGNORE INTO graph\\\_nodes ... VALUES ('concept','存在',...)

INSERT OR IGNORE INTO graph\\\_edges (src,dst,relation,weight,pred\\\_error,...)

\&#x20;   VALUES ('自我','存在','related\\\_to',1.0,0.3,...)
```

档案注释解释了为什么必须种这条边：**否则静默规划取 highest\_pe\_edge 为 None，前几小时 latent\_intention 永远为空**。`pred_error=0.3` 特意低于降级森林 HOT 阈值的历史值 0.5、高于新边 0.15，保证它既参与 G 计算又不喧宾夺主。



1. **内稳态 / 自我模型单行**：`homeostatic_state`（id=1）、`self_model`（id=1）各 INSERT OR IGNORE 一行，供 R17 域校验与检查点回滚有落点。

2. **11 个触发器初始置信度**（触发器的 type 是主键，base\_conf=conf）：

   `time-night 0.8中 / time-day 0.3低 / silence 0.6中 / emotion-shift 0.7高 / highlight 0.6高 / return-1h 0.3低 / return-6h 0.5低 / return-24h 0.7中 / return-over 0.9高 / knowledge-gap 0.5低 / associative 0.55低`—— 冷启动即有完整触发器表，主动对话引擎第一天就能评估。

另外 `_seed()` 会先调用 `app/proactive/settings.ensure_defaults(self)` 播种 system\_settings 默认键值（见 FP-22）。

### 2.6 `_now()` 与时间格式约定



```
def \\\_now() -> str:

\&#x20;   return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
```

全库时间统一为**本地时区 ISO 串、秒级精度**（带 +08:00 偏移）。这个格式约定在方案文档《认知闭环修复 v0.2》里被反复强调：SQLite 的 `datetime('now')` 是 UTC + 空格分隔，与库内本地 ISO 串做字符串比较会失真 —— 所以全库写入一律走 `_now()`。



***

## 3. 实现后能做到什么

### 3.1 能力清单（依据档案 META 与源码）



1. **单一事实源**：任何模块 `from app.db import db; db.conn()` 即可读写全部状态；`life/state.py` 在其上做域校验 / 快照 / 回滚，`maintenance` 归档读它，`api.py` 汇流全系统。

2. **60 秒 tick 不被磁盘拖慢**：WAL + synchronous=NORMAL 组合让生命循环的每次全量快照写都是内存级 WAL 追加，checkpoint 由 1000 页阈值自动触发。

3. **老库零迁移成本升级**：从最早版本一路升级到 v2 十系统，全部由 `_migrate()` 幂等补列 + IF NOT EXISTS 建表完成，不需要删库。

4. **冷启动即有 "最小困惑"**：种子边「自我 —related\_to→存在 pred\_error=0.3」保证静默规划第一天就能产出 latent\_intention，主动对话的 incubation 触发器有原料。

5. **记忆永不删除**：Schema 层只提供 `archived` 标记位（episodic/semantic/emotional 均有），代码层不提供 DELETE—— 原则 8「永不删除」的持久化落点。

6. **跨批次的表结构可追溯**：SCHEMA 按原生 / R0–R24 /ash A–E /v2 四段注释分区，新表追加到末尾不动旧表，`scripts/build_archive.py` 的 ORDER 清单强制新文件登记，档案新鲜度测试保证代码与档案同步。

### 3.2 可验证的行为（测试证据）

`tests/conftest.py` 全局关闭 R0 探测与生命循环（测试离线化）；`tests/test_life.py` 的 R0/R1/R16/R17 用例断言：PRAGMA 固化、种子边存在、Key 探测三态、tick 回充、校验拒写、检查点环形、回滚。也就是说，本节描述的全部机制都被测试固定，改坏会红。



***

## 4. 边界与档案未明确项



* 档案未明确列出 SCHEMA 的精确表总数（约 40+ 张），本论文按批次叙述，不给出可能失真的数字。

* 档案未明确 SQLite 版本要求；方案文档 v0.2 提到 `unixepoch()` 需要 sqlite3 ≥ 3.38，属 "可选更稳" 路径，非当前实现依赖。

* 外键 ON 是防御性开启，实际表结构以 CHECK 约束 + UNIQUE 约束为主，档案未明确哪些列存在真实 FOREIGN KEY 引用。