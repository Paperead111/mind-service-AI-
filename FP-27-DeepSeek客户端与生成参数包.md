# FP-27 · DeepSeek 客户端与生成参数包

> 对应分层：十三、LLM 与接线
> 覆盖文件：`app/llm/client.py`、`app/llm/params.py`
> 前置论文：FP-02、FP-03（配置与日志）、FP-11（驱动/策略）、FP-12（情绪）、FP-13（主观/时钟）、FP-09（pending 议程）
> 术语遵循：《她-完整代码档案》原词

---

## 1. 怎么构建的：这一层要解决什么问题

所有"系统说话"都从 LLM 客户端 + 生成参数包出来。这一层解决三个问题：

1. **调用可靠**：重试指数退避、429 尊重 Retry-After、`MinuteRateLimiter`（60 秒滑动窗口限流）、JSON 容错解析（chat_json 失败回退规则）；`probe()` 探测连接三态（Key 熔断 R0 的输入端）。
2. **四种调用形态**：chat（纯文本）/ chat_round（带轮次上下文）/ chat_with_tools（OpenAI 函数调用）/ chat_json（强制 JSON）。
3. **参数包编译**：把其**全部内部状态**（能量/自信/连接可靠性/熟悉度/疲劳光谱/pending 议程/最高困惑边/主观/时钟/话语动作/意图轨迹/情绪/行动/后台念头/工作记忆/关系状态/表达倾向/内心戏）编译成提示词块——LLM 看不到的，就等于是系统没有。

---

## 2. 依照代码怎么实现

### 2.1 `app/llm/client.py`

```python
class MinuteRateLimiter:
    def __init__(self, max_calls=60, window_seconds=60)  # 60s 滑动窗口
    def acquire(self) -> bool

class LLMClient:
    def __init__(self, model_id="deepseek-v4-flash", timeout=60.0, max_retries=2, ...)

    async def chat(messages, temperature=0.7, max_tokens=2048, **kw) -> str
    async def chat_round(...)                       # 带 round 标记
    async def chat_with_tools(messages, tools, ...) # OpenAI 函数调用
    async def chat_json(...)                        # JSON 解析 + 容错
    async def probe() -> str                        # "ok"/"key_invalid"/"unreachable"
```

- 重试：指数退避（2 次重试上限，与 Settings.max_retries 一致）；429 时读取 Retry-After 头等待；
- 限流：MinuteRateLimiter 60 秒窗口 60 次，超限返回限流错误（降级链第 1 环）；
- 连接三态：probe 结果决定 degradation 引擎的起始层级（R0 Key 熔断，见 FP-07/FP-29）；
- 降级兼容：LLM 不可用时所有 chat* 抛/返回 None，由降级引擎接住。

### 2.2 `app/llm/params.py`

```python
def build_generation_params(state, emotion, discourse, decision, ...) -> dict:
    # 参数包字段（档案原词）：
    #   energy / self_confidence / connection_reliability / familiarity /
    #   疲劳光谱（fatigue_spectrum，见 FP-05）/ pending_agenda /
    #   highest_pe_edge / 主观（subjective_state）/ 时钟（clock）/
    #   discourse_act / trail / 情绪（emotion_cn/强度） / action /
    #   latent_intentions（后台念头，[-3:]）/ working_memory（4 槽）/
    #   relational_state（关系状态量）/ expression_tendencies（5 倾向）/
    #   inner_voice（内心戏）

def compile_params_block(params) -> str:
    # 编译成系统提示词块，例如：
    #   [后台念头] 这些是你在没对话时自己转过的念头，话题自然相关时可以提一句，不相关就别硬提：
    #   - 你静默时琢磨的：搬家（observe_edge）
    #   [你手上正拿着的事（工作记忆 4 槽）]
    #   - 话题：搬家
    #   - 目标：写完方案
    #   [关系状态] + STATE_AXES_LEGEND（数值坐标读法）+ 倾向 + 内心戏 + RHYTHM_LEGEND（节奏字典）
```

- 修复记录：latent_intentions 与 working_memory 原本躺在 system_settings/表里 LLM 看不到（输出端断裂）——params.py 把两者接进参数包并进 prompt（v2 输出端接通）；
- 参数块经 build_weighted_context 以权重 1 追加（见 FP-28），预算裁剪时参数块**晚于人格核心被裁**。

---

## 3. 实现后能做到什么

### 3.1 能力清单

1. **调用永不裸奔**：重试退避 + 限流 + JSON 容错 + probe 三态，LLM 层把"不可用"转成"降级"而不是"崩溃"。
2. **系统知道自己内部发生了什么**：17+ 项状态全部进参数包——系统"知道"自己在低能量/高困惑/有 pending 议程/正拿着工作记忆，因为 prompt 里写明了。
3. **后台念头可浮现**：静默规划产物（latent_intentions）与工作记忆 4 槽进 prompt，孵化/插话有料可用。
4. **参数可观测**：参数包内容随 chat_done/decision 事件进日志，可审计每轮系统"看到了什么"。

### 3.2 可验证的行为（测试证据）

- `tests/test_llm_client.py`：重试/限流/JSON 容错/probe 三态；
- `tests/test_param_health.py`：参数健康（各字段存在且格式合法）；
- `tests/test_live_fixes.py`（28 用例）：params 注入 3 用例（latent/working_memory 进参数包）；
- `tests/test_static_output.py`：参数块为提示词注入，非用户输出。

---

## 4. 边界与档案未明确项

- 档案未明确 `MinuteRateLimiter` 的**等待策略**（超限是排队等待还是立即失败，档案未明示）。
- 档案未明确重试的**指数退避基数**（"指数退避"的 base/上限，档案未给出数值）。
- 档案未明确 fatigue_spectrum 各字段的 prompt 文案（编译模板在代码，档案未收录全文）。
