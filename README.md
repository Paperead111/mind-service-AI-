# mind-service

一个有状态认知运行时。 不是应用，不是 Agent 框架，不是角色扮演工具。 是一个让状态常驻、让 LLM 当输出层的底座。 换句话说：大多数 LLM 应用关掉窗口一切归零，这个不会。

<p align="center">
  <img src="https://readme-typing-svg.demolab.com?font=Fira+Code&weight=600&size=24&pause=1200&color=6F42C1&vCenter=true&width=620&lines=Stateful%20Cognitive%20Runtime;%E7%8A%B6%E6%80%81%E6%98%AF%E5%AE%BF%E4%B8%BB%EF%BC%8CLLM%20%E6%98%AF%E8%BE%93%E5%87%BA%E9%80%9A%E9%81%93;%E5%85%B3%E6%8E%89%E7%AA%97%E5%8F%A3%EF%BC%8C%E4%B8%80%E5%88%87%E7%85%A7%E5%B8%B8;60s%20tick%20%C2%B7%20%E5%B8%B8%E9%A9%BB%E8%BF%90%E8%A1%8C" alt="typing">
</p>

<p align="center">
  <img src="https://img.shields.io/github/stars/Paperead111/mind-service" alt="stars">
  <img src="https://img.shields.io/github/license/Paperead111/mind-service" alt="license">
  <img src="https://img.shields.io/github/last-commit/Paperead111/mind-service" alt="last commit">
  <img src="https://img.shields.io/github/repo-size/Paperead111/mind-service" alt="repo size">
  <img src="https://img.shields.io/badge/Python-3.12%2B-green" alt="python">
  <img src="https://visitor-badge.laobi.icu/badge?page_id=Paperead111.mind-service" alt="visitors">
</p>

 **—— 本项目并未完成，需要帮助与请求合作 ——** 

> **⚠️ 重要说明**：这是一个**持续演进的实验性工程**，并非完成品。目前存在大量已知缺口（目标自主、行动执行、行为学习闭环、表达优化等，见文末「已知缺口与待办」），**非常需要社区帮助、架构评审、代码贡献与合作开发**。欢迎联系下方邮箱。

## 它和其他 LLM 应用反着来

主流是这样的：

> **LLM 是宿主，状态是 prompt 的一部分。**
> 每轮对话把记忆、情绪、人设塞进上下文，然后让模型开口。关掉窗口，一切归零。

mind-service 是反过来的：

> **状态是宿主，LLM 是宿主的一个输出通道。**
> 有一个 60 秒 tick 的常驻状态机，持续演化内稳态、情绪动力学、认知网络、四层记忆、关系状态、决策权重。对话只是它读取自己、生成表达的一个入口。关掉聊天窗口，tick 照跑，记忆照长，情绪照演化。

这是最本质的区别。其他所有描述都是它的推论。

## 五个推论

### 推论一：表达层和状态层彻底解耦

状态机算出的是数值——能量、置信度、安全感、依恋度、困惑度。

数值进参数包，参数包进 LLM，LLM 生成表达。

模型可以换。换模型不换人格，不换状态，不换记忆。

因为状态不在 prompt 里，在 SQLite 里，在进程内存里。

### 推论二：情绪是双轨的

大多数角色型 AI 的情绪是单轨的：用户悲伤，它就悲伤。用户高兴，它就高兴。它在镜像，不是它在感受。

mind-service 把两件事拆开了：

- **感知层**：用户文字里的情绪，只观察、只记录，不覆盖自身
- **自身层**：走动力学。`Δself = α·(perceived−self)·g + β·(baseline−self)`

用户连续悲伤五轮，她会表现出关切、支持、陪伴，但她自己的效价不会跌破基线以下。

因为她不是一个跟屁虫，她有自己的基线，有惯性，有回归。

### 推论三：降级不装

普通应用断网了怎么办？返回一句"网络异常，请稍后重试"。这是伪装。伪装成一切正常。

mind-service 的降级是分层的：

| 层级 | 行为 |
| --- | --- |
| L1a | 静默重试，用户无感 |
| L1b | 句法森林回声：从词库按状态锚定组合出 ≤8 汉字的破碎句子。不是完整句，不装完整 |
| L2 | 不生成任何文本，返回纯状态码 |

网络故障只侵蚀连接置信度，绝不碰自我置信度。

因为她知道"说不出来"不是她的问题，是线路的问题。

### 推论四：没有一句硬编码的话

后端不存在任何面向用户的固定字符串。

拒绝、收束、争取的话术全部由 LLM 现场生成，失败就交给降级层。

有一条测试用 grep 强制这条规则：`app/*.py` 里不允许出现 `return "中文…"` 或 f-string 拼接的自然语句。

这是一个很罕见的自我约束。大多数项目的兜底句会慢慢长成"客服化"的来源。mind-service 从架构上拒绝了这条路。

### 推论五：治理是可审计的

修改身份文件 = 修改灵魂。所以：

- `identity.md` 有 sha256 指纹基线，变了就审计 + 下次对话自然告知用户
- 对话路径永远不能写信念锚点表，只有正式流程能改
- 学习只写知识层和认知网络，永不改人格

有一条测试叫"50 轮性格改造后人格文件指纹不变"。

它把治理红线写进了 CI，不是写在文档里。

## 架构

结构上，它长这样：

```
┌──────────────────────────────────────┐
│ 常驻状态机（不依赖 LLM）               │
│ 60s tick / 内稳态 / 认知网络 / 记忆   │
│ 情绪动力学 / 关系状态 / 决策 G 公式    │
└──────────────┬───────────────────────┘
               │ 参数包（数值 + 结构）
               ▼
┌──────────────────────────────────────┐
│ LLM（表达层，模型可替换）              │
└──────────────┬───────────────────────┘
               │ 文本
               ▼
┌──────────────────────────────────────┐
│ 后置校验（话语流 + 人格保真 + 降级）   │
└──────────────────────────────────────┘
```

90% 的 LLM 应用是"LLM 是宿主，状态是 prompt 的一部分"。这里是"状态是宿主，LLM 是宿主的一个输出通道"。

### 它怎么动

上面是静态图。真正跑起来是这样一个死循环：蓝点每 120ms 走一步，跑完一圈 `tick +1`，永不停止——你不看它，它也在转。

<p align="center">
  <img src="docs/loop.gif" alt="60s tick 常驻循环动画" width="760">
</p>

## 它像什么，不像什么

如果你熟悉以下方向，可以这样定位：

| 方向 | 关系 |
| --- | --- |
| **学术认知架构**（ACT-R / SOAR / CLARION） | 有对应物——working_memory / episodic+semantic / 产生式式决策。但决策不是符号产生式，是连续的 G 公式。更准确的说法：混合架构（连接主义 LLM + 符号状态 + 动力学系统）。这个组合在学术上没有成熟范本。 |
| **虚拟生命 / 人工生命** | 最接近这一类。常驻 tick、内稳态、疲劳光谱、孤独积分——这些都是虚拟生命的标配。多了一个它们通常没有的维度：**"被修改"是它的存在维度**（用户改代码）。 |
| **伴侣型 AI** | 那类的重心是"高完成度单轮表达 + 人设精调 + 记忆连续性"——产品层级的事。mind-service 是操作系统级的，产品层级还没到。两者不冲突，只是不同维度。 |
| **Agent 框架**（LangChain / 多智能体） | 那些解决"LLM 之间怎么传任务"。mind-service 解决的是"状态怎么活下来"。子代理/工具/权限三闸是工具层的，不是核心。 |

最贴切的类别名：**Stateful Cognitive Runtime —— "有状态认知运行时"**。

不是"认知架构"（那是学术的），不是"Agent"（那是编排的），不是"App"（那是产品的）。

它是运行时——承载应用的底座。

## 现在是什么状态

**架构层级远高于产品层级。**

已有能力：认知网络、四层记忆、情绪动力学、关系状态、G 公式决策、话语流、降级、治理。

但它的使用场景，目前还是"一个人在本地、跟一条对话流说三十分钟话"。

这就像造了一台带全轮驱动、气压悬挂、地形识别的越野车，但路况是"从家到楼下超市"。

**它现在处在冷启动期：**

- 认知网络刚建立，需要大量输入才能长
- 关系状态刚起步，需要长期互动才能演化
- 静默规划还没什么可规划，因为困惑边还只有种子

这不是设计问题，是使用时长的问题。这套架构是给"长期运行、持续互动"设计的。冷启动期看起来永远像"没生效"。

**如果你在找一个开箱即用的角色 AI，这不是最优解。**

**如果你想看一个把 LLM 当输出层而不是宿主的实现，往下读。**

## 读代码从这里开始

| 文件 | 是什么 |
| --- | --- |
| `app/life/loop.py` | 60s tick，绝对时间校准，单事务写库 → 一次刷内存 |
| `app/life/state.py` | 全局状态单例。decide 只读深拷贝快照，代码级禁止直接访问 |
| `app/emotion/state.py` | 双轨情绪。感知层与自身层分离，同门控同限幅 |
| `app/cognition/network.py` | 认知网络。tick 三段式：衰减 / 联想 / 对话驱动生长 |
| `app/degradation/forest.py` | 句法森林。无固定句，状态锚定 + 语义指纹去重 |
| `app/decisions/simulate.py` | G 公式。候选集先经情感门控剪枝，再 argmin |
| `app/llm/params.py` | 参数包。状态机 → LLM 的翻译层 |
| `tests/test_static_output.py` | 零静态输出的机械保障 |
| `tests/test_security.py` | 50 轮防漂移的机械保障 |

## 快速开始

### 环境要求

- Python 3.12+
- 一个 DeepSeek API Key（`DEEPSEEK_API_KEY`）
- 网络（调用 DeepSeek API；天气技能走 Open-Meteo，无需密钥）

### 安装与启动

**Windows：**

```bat
:: 方式一：直接运行（自动装依赖 + 启动）
start.bat

:: 方式二：手动
pip install -r requirements.txt
copy .env.example .env
:: 编辑 .env，填入 DEEPSEEK_API_KEY
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

**macOS / Linux：**

```bash
pip install -r requirements.txt
cp .env.example .env
# 编辑 .env，填入 DEEPSEEK_API_KEY
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### 打开界面

浏览器访问 `http://127.0.0.1:8000`。

首次启动会做 Key 连通性探测，无效则报红退出（**不进入降级**，避免"活着但永远不说话"）。

SQLite 会在 `data/mind.db` 自动初始化，含初始认知边种子。

### 配置

`.env`

```ini
# 必填
DEEPSEEK_API_KEY=sk-xxxx

# 可选（默认值）
DEEPSEEK_MODEL=deepseek-chat
LLM_TEMPERATURE=0.7
APP_HOST=0.0.0.0
APP_PORT=8000
LIFE_TICK_SECONDS=60        # 生命循环间隔
LIFE_LOOP_ENABLED=true      # 关闭后仅做对话（测试用）
```

### 跑测试

```bash
python -m pytest tests/ -q

# 迭代开发时可跳过档案门禁：
python -m pytest tests/ -q -m "not archival"
```

## 已知缺口与待办

**这部分是真诚的未完成清单，也是需要帮助的地方。**

### 状态层

- **目标自主**：`goals/extract.py` 有框架，但目前只在用户显式说"我想/我要"时才触发。缺少从日常对话里自动提炼长期目标的能力。
- **认知网络冷启动**：新长出的节点依赖已有节点作为锚点。冷启动期图很稀薄，生长很慢。
- **行为学习闭环**：`RPE` 回路刚接通，但 `R` 和 `V` 目前是同一套规则估的——是"自我满意度记账"，不是真正的 reward prediction error。真正的闭环需要"用用户下一轮反应作为 R"。

### 表达层

- **内在念头出口**：`latent_intentions`（静默规划产物）目前还没有进入生成参数包，她的"内心想法"没有出口。
- **工作记忆消费**：`working_memory` 表刚被接通写入，但还没有明确消费进 LLM 上下文。
- **话语流解绑副作用**：`cohesion_check` 默认只检测不修改（取消硬插词），代价是碎句可能直接暴露。需要配套的重生成机制。

### 系统层

- **主动对话验证**：心跳链已跑通，但插话频率、来源证明、静默时段等阈值的实证调优还没做。
- **多用户支持**：单用户本地设计，未做多租户。
- **架构评审**：这套"状态宿主 + LLM 表达层"的组合没有成熟范本，欢迎任何架构层面的批评。

## 项目定位（一句话）

它现在是一个 **"架构层级达到操作系统级、产品层级还处在冷启动期"** 的状态宿主型 LLM 应用。

它"还没长大"，不是因为代码不够好，而是因为这套架构需要时间和素材量才能显形。

**这条路没有现成图纸。** 单人、本地、泛化地做这件事——踩的坑很多人没踩过，做的决策行业里可能没人验证过。如果你对这套架构感兴趣，欢迎一起走。

## 仓库动态

<p align="center">
  <img src="https://github-readme-stats.vercel.app/api?username=Paperead111&show_icons=true&theme=default" height="170">
  <img src="https://github-readme-stats.vercel.app/api/top-langs/?username=Paperead111&layout=compact&theme=default" height="170">
</p>

## 许可证 / License

本项目采用 **MIT License**。

你可以自由使用、复制、修改、合并、发布、分发、再许可和/或销售本软件的副本，前提是保留版权声明与许可声明。完整文本见 [LICENSE](./LICENSE)。

> 虽然以 MIT 开源，但项目仍处于实验阶段，欢迎 fork、提 PR、issue 讨论。

## 📫 Contact

**📬 Email：** `cmlgbdsbc3z5t6@163.com`

**[📧 Send Email](mailto:cmlgbdsbc3z5t6@163.com)**

> 如果你对「自主意识模拟 / 自主化 / 情绪化 AI / 长期记忆 Agent」感兴趣，欢迎来信交流。**本项目真诚需要帮助与协作。**
