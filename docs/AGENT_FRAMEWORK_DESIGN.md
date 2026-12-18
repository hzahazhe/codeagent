# AgentForge：可扩展智能 Agent 框架设计文档

> 文档状态：Draft v1.2（主流技术实现修订）  
> 更新日期：2026-10-26  
> 目标读者：AI 应用工程师、后端工程师、项目评审者、面试官  
> 推荐实现语言：Python 3.12  

---

## 1. 项目摘要

AgentForge 是一个面向学习、作品集展示和实际应用开发的轻量级 Agent Runtime。它以 Agent Harness 作为统一运行外壳，以 Agent Loop 驱动单智能体决策，以 AgentGraph 编排确定性与智能节点，并提供模型适配、原生与 MCP 工具调用、上下文管理、RAG、长期记忆、多智能体协作、人工审批、任务恢复、运行追踪、自动化评测和受控自我进化等能力。

主流实现基线：`AgentGraph` 是领域概念，使用 LangGraph `StateGraph`、PostgreSQL checkpointer 和 interrupt/resume 落地；Celery + Redis 负责索引、Graph Run 和评测等粗粒度后台任务；FastAPI 提供 API/SSE；PostgreSQL + pgvector 保存业务事实、事件、Checkpoint 和向量。框架不再自研通用消息队列或图执行引擎。

本项目不以“封装一次模型聊天接口”为目标，而是重点解决真实 Agent 系统中的工程问题：

- Agent 如何规划并执行多步任务；
- 如何安全、可靠地调用外部工具；
- 如何控制上下文长度和 Token 成本；
- 如何区分会话历史、长期记忆和知识库；
- 如何处理中断、重试、重复执行和死循环；
- 如何让高风险操作经过人工确认；
- 如何追踪 Agent 每一步为什么这样执行；
- 如何通过评测证明框架迭代后确实变好。

框架同时提供一个参考应用 **Project Copilot**。该应用可以读取软件项目资料、回答带来源的问题、制定任务计划、记住技术决策、调用项目工具，并在写文件等操作前请求用户批准。

---

## 2. 项目目标

### 2.1 核心目标

1. 提供稳定、可恢复的 Agent Loop。
2. 使用 Agent Harness 统一管理上下文、能力、安全、预算和生命周期。
3. 使用 AgentGraph 编排 Agent、工具、条件、并行、审批和子图节点。
4. 支持多个模型提供者，但业务层不依赖特定模型 SDK。
5. 支持通过 JSON Schema 注册和调用工具。
6. 支持会话上下文、项目知识库和长期记忆。
7. 支持工具权限、人工审批和执行沙箱。
8. 保存完整运行轨迹，方便调试、重放和评测。
9. 支持通过固定数据集评估 Agent 的正确性、成本和延迟。
10. 支持通过 MCP 接入标准化的外部 Tools、Resources 和 Prompts。
11. 支持由 Coordinator 管理的多智能体任务拆分、委派、审查和汇总。
12. 支持基于失败、反馈和评测数据生成改进候选，并通过评测、审批、灰度和回滚完成受控进化。
13. 形成一个具备工程深度、可以用于求职展示的完整项目。

### 2.2 非目标

第一版不实现以下能力：

- 大规模、无中心、无限制的多 Agent 自组织协作；
- Agent 自主创建或修改 Agent；
- 通用浏览器自动化平台；
- 分布式工作流调度系统；
- Kubernetes 多集群部署；
- 通用插件市场；
- 跨领域本体、开放式语义推理和大规模社区发现等复杂知识图谱；代码 AST/符号关系索引及带证据、受约束的轻量记忆关系图不在此限制内；
- 无监督操作生产环境。

这些能力可以作为后续扩展，但不应影响核心版本交付。

---

## 3. 参考应用：Project Copilot

### 3.1 使用场景

Project Copilot 是构建在 AgentForge 之上的项目智能助手，主要演示以下能力：

- 导入 README、设计文档和源代码；
- 根据项目资料回答问题，并给出文件和行号来源；
- 搜索项目目录和读取文件；
- 制定开发或排障计划；
- 记住项目语言、数据库和架构决策；
- 运行测试或静态检查；
- 修改文件前请求人工批准；
- 展示每次模型决策、工具调用和验证过程。

### 3.2 示例任务

```text
用户：分析订单服务的认证流程，并给出重构计划。

Agent：
1. 检索项目架构文档；
2. 搜索认证相关文件；
3. 读取关键代码；
4. 提取当前认证流程；
5. 识别风险和耦合点；
6. 输出带来源的重构方案。
```

```text
用户：按照方案修改认证中间件并运行测试。

Agent：
1. 读取相关文件；
2. 生成修改方案；
3. 请求用户批准写入；
4. 批准后修改文件；
5. 运行测试；
6. 验证结果；
7. 保存项目经验和任务结果。
```

---

## 4. 功能需求

### 4.1 Agent 管理

- 创建、查看、更新和停用 Agent；
- 配置模型、系统提示、工具、最大步数和预算；
- 保存提示词版本；
- 支持不同 Agent 使用不同权限策略。

### 4.2 会话与任务

- 创建会话 Thread；
- 在会话中提交消息；
- 每条用户请求产生独立 Run；
- Run 支持暂停、恢复、取消、失败和超时；
- 保存 Run 中的所有 Step。

### 4.3 模型调用

- 支持文本回复；
- 支持结构化输出；
- 支持工具调用；
- 记录 Token、延迟、模型和完成原因；
- 支持超时和有限重试；
- 支持 Mock 模型进行测试。

### 4.4 工具调用

- 通过统一接口注册工具；
- 自动生成模型可理解的工具 Schema；
- 校验参数；
- 支持超时、取消和错误归一化；
- 标记工具的权限等级与副作用；
- 支持幂等键，避免重复执行写操作。

### 4.5 上下文管理

- 加载系统规则、任务状态、最近消息、长期记忆和 RAG 结果；
- 根据 Token 预算裁剪上下文；
- 对较早会话进行摘要；
- 避免把工具返回内容当作系统指令；
- 保存本次实际使用的上下文来源。

### 4.6 记忆

- 自动提取长期记忆候选；
- 支持用户、项目、会话三种作用域；
- 支持语义记忆和情景记忆；
- 支持去重、冲突、版本和过期；
- 支持查看、修改和删除记忆；
- 记忆必须可以追溯到来源事件。

### 4.7 RAG

- 上传或同步项目文档；
- 文档解析、分块、向量化和索引；
- 关键词与向量混合检索；
- 返回文档、文件路径和行号来源；
- 文档更新后能够重建相关索引。

### 4.8 安全与审批

- 工具执行前进行策略判断；
- 高风险操作创建 Approval；
- Run 在等待批准时持久化状态；
- 用户批准后从断点继续；
- 用户拒绝后将拒绝原因返回 Agent。

### 4.9 可观测性与评测

- 展示完整执行轨迹；
- 统计 Token、成本、延迟和工具调用；
- 记录提示词和模型版本；
- 支持固定数据集批量评测；
- 支持比较两个提示词或模型版本。

### 4.10 自我进化

- 收集显式反馈、隐式失败信号和确定性执行结果；
- 聚合同类失败并生成结构化改进假设；
- 为 Prompt、检索策略和程序经验生成版本化候选；
- 在隔离环境中进行目标评测、回归评测和安全评测；
- 支持人工审批、低流量灰度、指标监控和一键回滚；
- 禁止候选自行提升权限或绕过安全规则。

### 4.11 MCP 集成

- 注册和管理本地或远程 MCP Server；
- 支持 stdio 与 Streamable HTTP；
- 发现并适配 MCP Tools、Resources 和 Prompts；
- 通过统一 Policy Engine 管理 MCP 权限；
- 记录协议版本、能力快照、调用结果和健康状态；
- 支持超时、取消、能力变化和服务断开。

### 4.12 多智能体协作

- Coordinator 将复杂目标拆分为带依赖的子任务；
- 由 Coordinator 生成受约束的执行计划，并由唯一的 LangGraph Runtime 路由到专业 Agent 节点；
- 支持流水线、Fan-out/Fan-in、Reviewer 和 Handoff；
- 使用结构化消息、Task Board 和 Artifact 共享结果；
- 控制全局预算、并发、权限和取消传播；
- 保存完整委派图、任务状态和协作轨迹。

### 4.13 Agent Harness

- 为不同 Agent Loop 提供统一运行环境；
- 统一挂载 Native Tool、MCP、A2A 和 Skill 能力；
- 统一执行权限、预算、沙箱、脱敏和审计；
- 支持 Middleware、Hook 和生命周期事件；
- 为每次 Run 保存不可变运行配置快照；
- 提供暂停、恢复、取消和错误隔离。

### 4.14 AgentGraph

- 通过版本化 DSL 定义图；
- 支持 Agent、Tool、MCP、A2A、Condition、Parallel、Join、Approval 和 Subgraph 节点；
- 支持静态校验、条件路由、有限循环和状态合并；
- 支持 Checkpoint、重试、补偿和版本迁移；
- 支持 Graph 与 Node 级别追踪、评测和可视化；
- 保证节点调用仍受 Harness 的权限和预算约束。

---

## 5. 非功能需求

### 5.1 可靠性

- 任意一步完成后都可以保存 Checkpoint；
- 服务重启后可以恢复未完成任务；
- 写操作具有幂等保护；
- 同一 Run 不允许被多个 Worker 同时执行；
- 模型或工具失败不能导致运行记录丢失。

### 5.2 性能

- 普通只读请求的框架额外延迟目标小于 300ms，不含模型响应时间；
- 记忆和知识库检索 P95 小于 500ms；
- 运行状态更新可在 1 秒内推送到前端；
- 第一版支持单实例 20 个并发 Run。

### 5.3 可维护性

- 核心领域逻辑不依赖 Web 框架；
- 模型、向量库和工具均通过接口解耦；
- 核心状态转换拥有单元测试；
- 数据库变更通过迁移脚本管理；
- 所有重要配置可以通过环境变量覆盖。

### 5.4 安全性

- API 需要身份认证；
- 数据按用户和项目隔离；
- 密钥不进入数据库、日志或模型上下文；
- 文件工具只能访问允许的工作目录；
- 外部内容默认是不可信数据；
- 删除记忆后必须从检索索引中移除。

---

## 6. 总体架构

```mermaid
flowchart TD
    UI[Web UI / CLI] --> API[FastAPI API]
    API --> RM[Run Manager]

    RM --> H[Agent Harness]
    H --> LOOP[Agent Loop]
    H --> GR[AgentGraph Runtime]
    GR --> AN[Agent Node]
    AN --> LOOP
    GR --> CO[Multi-Agent Coordinator]
    CO --> GC[Graph Fragment Compiler]
    GC --> GR
    H --> CE[Context Engine]
    H --> LP[LLM Provider]
    H --> PE[Policy Engine]
    H --> TE[Tool Executor]
    H --> VE[Result Verifier]
    H --> BM[Budget Ledger]
    H --> SB[Sandbox]

    CE --> HS[Conversation History]
    CE --> MS[Memory Store]
    CE --> RAG[RAG Retriever]

    TE --> TR[Capability Registry]
    TR --> NT[Native Tools]
    TR --> MA[MCP Adapter]
    MA --> MC[MCP Client Manager]
    MC --> MPS[MCP Servers]
    PE --> AP[Interaction Service]

    H --> DB[(PostgreSQL + pgvector)]
    GR --> DB
    CO --> DB
    H --> EQ[Event Stream]
    GR --> EQ
    EQ --> UI
    DB --> EV[Evaluation & Tracing]
    EV --> EE[Evolution Engine]
    EE --> CR[Candidate Registry]
    CR --> AP
    CR --> H
```

### 6.1 分层

```text
接口层       REST API、SSE、Web UI、CLI
应用层       Run Manager、Coordinator、Graph Service、LangGraph Runtime、Interaction、Document、Evolution Service
领域层       Agent Harness、Agent Loop、AgentGraph、Context、Memory、Policy、Verifier、MCP Adapter
基础设施层   PostgreSQL、模型 SDK、MCP SDK、Embedding、文件系统、日志
```

领域层只能依赖抽象接口，不能直接依赖具体模型 SDK 或数据库实现。

### 6.2 架构不变量

为避免 Harness、Graph、多智能体和工具系统互相争夺职责，所有实现必须遵守以下不变量：

| 不变量 | 唯一所有者 | 其他模块的角色 |
|---|---|---|
| Graph 节点编排 | `LangGraph Runtime` | Coordinator 只生成计划；Celery 只调度整个后台任务；Task Board 只做查询投影 |
| 运行环境 | `Agent Harness` | Loop 和 Graph 通过 Harness 使用能力和资源 |
| 能力目录 | `Capability Registry` | Native Tool Registry、MCP、A2A 是 Provider |
| 预算余额 | `Budget Ledger` | Graph、Agent、Tool 只申请 Reservation |
| 业务级重试 | `AgentGraph/Harness Retry Controller` | Provider 只报告错误和可重试性 |
| 用户交互 | `Interaction Service` | Approval、Elicitation、Auth 都映射到统一暂停机制 |
| 状态事实 | 追加式 `Event Log` | Checkpoint 是恢复快照；Task Board/UI 是投影 |
| 权限裁决 | `Policy Engine` | Tool、MCP、A2A 和 Graph Node 不自行放宽权限 |

状态层级固定为：

```text
Root Run                         用户请求的最终状态
└── Harness Session             不可变运行环境快照
    └── Graph Run               流程执行状态
        └── Graph Node Run      唯一节点调度状态
            └── Agent Run       AgentNode 内部 Loop 状态
                └── Attempt     一次模型、工具或远程调用尝试
```

`AgentTask` 是 `GraphNodeRun` 的业务视图，`Task Board` 是读取投影，两者不得独立推进执行状态。

所有版本化对象遵守：

```text
运行中快照不可变
新配置只创建新版本
发布只移动新 Run 的默认版本指针
旧 Run 继续使用原版本或经过显式迁移
```

---

## 7. Agent Loop 执行模型

### 7.1 状态机

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> RUNNING
    RUNNING --> WAITING_APPROVAL
    WAITING_APPROVAL --> RUNNING: approved
    WAITING_APPROVAL --> RUNNING: rejected observation
    RUNNING --> COMPLETED
    RUNNING --> FAILED
    RUNNING --> TIMEOUT
    PENDING --> CANCELLED
    RUNNING --> CANCELLED
    WAITING_APPROVAL --> CANCELLED
```

合法状态：

```text
PENDING
RUNNING
WAITING_APPROVAL
COMPLETED
FAILED
CANCELLED
TIMEOUT
```

### 7.2 执行循环

```python
async def run_agent(run_id: UUID) -> RunResult:
    state = await run_repository.lock_and_load(run_id)

    while state.step_count < state.limits.max_steps:
        limits.ensure_available(state)

        context = await context_engine.build(state)
        response = await llm_provider.generate(
            messages=context.messages,
            tools=tool_registry.schemas_for(state.agent),
            response_schema=AgentDecision,
        )

        step = await step_repository.save_model_response(state, response)

        if response.final_answer is not None:
            verification = await verifier.verify_final_answer(state, response)
            if verification.accepted:
                return await complete_run(state, response.final_answer)
            await state.add_observation(verification.feedback)
            continue

        for tool_call in response.tool_calls:
            policy = await policy_engine.evaluate(state, tool_call)

            if policy.denied:
                await state.add_observation(policy.as_observation())
                continue

            if policy.requires_approval:
                await approval_service.create(state, tool_call)
                await checkpoint_service.save(state)
                return RunResult.waiting_for_approval(state.run_id)

            result = await tool_executor.execute(state, tool_call)
            await state.add_observation(result)
            await checkpoint_service.save(state)

    return await fail_run(state, code="MAX_STEPS_EXCEEDED")
```

### 7.3 停止条件

满足任一条件即停止：

- 模型返回最终回答且验证通过；
- 达到最大步数；
- 达到 Token 或金额预算；
- 达到总运行时间限制；
- 用户取消任务；
- 连续出现不可恢复错误；
- 检测到重复调用循环；
- 策略引擎拒绝继续执行。

### 7.4 循环检测

为每次工具调用生成指纹：

```text
fingerprint = hash(tool_name + canonical_json(arguments))
```

默认规则：

- 连续两次完全相同的只读调用：向模型返回重复提醒；
- 连续三次相同调用：终止 Run；
- 写操作使用相同幂等键时，不再次执行；
- 结果未发生变化但计划重复时，要求模型重新规划。

### 7.5 Loop 阶段模型

Agent Loop 统一抽象为七个阶段：

```text
Perceive → Contextualize → Decide → Act → Observe → Verify → Stop/Continue
```

| 阶段 | 输入 | 输出 |
|---|---|---|
| Perceive | 用户消息、事件、任务状态 | 标准化输入 |
| Contextualize | 输入、历史、记忆、知识 | Token 预算内上下文 |
| Decide | 上下文、工具 Schema | 最终回答或结构化行动 |
| Act | Tool/MCP/A2A 请求 | 执行结果 |
| Observe | 原始执行结果 | 规范化 Observation |
| Verify | 目标、证据、当前状态 | 通过、修订或失败 |
| Stop/Continue | 验证结果和预算 | 完成或下一轮 |

每个阶段都产生可追踪事件并允许 Harness Middleware 介入，但 Middleware 不能修改不可变安全策略。

### 7.6 Loop 策略

框架支持多种 Loop 策略，由 Agent Profile 显式选择：

| 策略 | 适用场景 | 特点 |
|---|---|---|
| `react` | 开放式探索、短工具链 | 思考一次、行动一次、观察后继续 |
| `plan_execute` | 多步骤且依赖明确的任务 | 先生成计划，再逐步执行和修订 |
| `reflect_verify` | 高正确性任务 | 执行结果经过独立验证或反思 |
| `direct_tool` | 已知工具和参数的简单任务 | 减少模型轮次和成本 |
| `graph_node` | 由 AgentGraph 调度的子任务 | 受节点输入、输出和预算约束 |

策略接口：

```python
class AgentLoop(Protocol):
    async def initialize(self, request: AgentRequest) -> RunState: ...

    async def next(self, state: RunState) -> LoopTransition: ...

    async def resume(self, checkpoint: Checkpoint, event: ResumeEvent) -> RunState: ...

    async def cancel(self, state: RunState, reason: str) -> None: ...
```

`AgentLoop` 只负责单个 Agent 的动态决策。跨节点依赖、并行和图级补偿由 AgentGraph Runtime 负责，权限、资源和生命周期由 Agent Harness 负责。

### 7.7 流式输出与提交语义

流式传输分为三类，不能混用：

| 流 | 内容 | 是否已经验证 |
|---|---|---|
| Progress Stream | 节点、检索、工具和审批进度 | 不适用 |
| Provisional Answer Stream | 模型生成中的临时文本 | 否 |
| Committed Answer | Result Verifier 接受的最终回答 | 是 |

默认模式为 `verified_buffered`：

```text
进度事件立即流式发送
→ 最终文本在服务端缓冲
→ Result Verifier 校验
→ 通过后发送 answer.committed
→ 失败则进入修订，不向用户提交错误文本
```

低风险聊天可以显式选择 `optimistic` 模式，但 UI 必须区分：

```text
answer.provisional
answer.retracted
answer.committed
```

结构化决策、Tool Call、Graph Command 和 Approval Request 永远使用提交后语义：

```text
接收完整内容
→ 解析
→ Schema 校验
→ Policy 校验
→ 持久化 Step
→ 执行或请求审批
```

禁止根据尚未完成的 Tool Call 参数提前产生副作用。模型连接中断时，未提交的结构化输出整体丢弃。

---

## 8. Agent Harness 运行外壳

### 8.1 定义

Agent Harness 是模型与生产环境之间的统一运行外壳。它负责为 Agent Loop 提供上下文、能力、安全边界、持久状态、预算、观测和生命周期管理。

可以把三者理解为：

```text
Agent Harness：Agent 在什么环境中运行
Agent Loop：单个 Agent 如何循环思考和行动
AgentGraph：多个确定性或智能节点如何组合
```

Harness 不负责决定具体业务步骤；它保证无论使用哪种 Loop、模型或 Graph，运行时都遵循一致的安全、资源和审计规则。

### 8.2 总体结构

```mermaid
flowchart TD
    REQ[Agent Request] --> H[Agent Harness]

    H --> LC[Lifecycle Controller]
    H --> CB[Context Builder]
    H --> MR[Model Router]
    H --> CR[Capability Registry]
    H --> PE[Policy Engine]
    H --> BM[Budget Ledger]
    H --> CP[Checkpoint Store]
    H --> OB[Observability]

    LC --> LOOP[Agent Loop]
    CR --> NT[Native Tools]
    CR --> MCP[MCP]
    CR --> A2A[A2A Agents]
    CR --> SK[Skills]
    PE --> SB[Sandbox]
    LOOP --> GRAPH[AgentGraph Node Result]
```

### 8.3 Harness 职责

| 领域 | Harness 职责 |
|---|---|
| 生命周期 | 初始化、运行、暂停、恢复、取消和清理 |
| 配置 | 解析 Agent、模型、Prompt、工具和策略版本 |
| 上下文 | 注入用户、项目、会话、记忆和知识 |
| 能力 | 挂载 Native Tool、MCP、A2A 和 Skill |
| 安全 | 权限判断、审批、沙箱和敏感信息保护 |
| 资源 | Token、时间、费用、并发和工具配额 |
| 持久化 | Run、Step、Checkpoint 和 Artifact |
| 韧性 | 超时、重试、取消、幂等和故障隔离 |
| 观测 | Trace、Metric、Event 和审计日志 |
| 评测 | 运行标签、版本信息和结果采集 |

### 8.4 Harness 配置

```yaml
harness:
  id: coding-harness
  version: 1.2.0

  loop:
    strategy: plan_execute
    max_steps: 12

  model:
    router_profile: coding-balanced
    fallback_enabled: true

  context:
    max_input_tokens: 24000
    memory_budget_ratio: 0.10
    rag_budget_ratio: 0.25

  capabilities:
    native_tools:
      - search_files
      - read_file
      - run_tests
    mcp_servers:
      - project-tools
    a2a_agents: []
    skills:
      - python-review

  policy:
    profile: coding-safe
    approval_for:
      - WRITE
      - EXTERNAL
      - DESTRUCTIVE

  sandbox:
    profile: project-isolated

  budget:
    max_tokens: 60000
    max_cost: 1.00
    timeout_seconds: 600

  observability:
    trace_content: false
    record_tool_arguments: redacted
```

配置必须不可变地绑定到一次 Run。运行途中修改 Agent 默认配置不能改变正在执行的 Run。

### 8.5 生命周期

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> INITIALIZING
    INITIALIZING --> READY
    INITIALIZING --> FAILED
    READY --> RUNNING
    RUNNING --> SUSPENDED
    SUSPENDED --> RUNNING
    RUNNING --> COMPLETED
    RUNNING --> FAILED
    RUNNING --> CANCELLED
    SUSPENDED --> CANCELLED
    COMPLETED --> CLEANING
    FAILED --> CLEANING
    CANCELLED --> CLEANING
    CLEANING --> CLOSED
```

生命周期钩子：

```text
before_initialize
after_initialize
before_context_build
after_context_build
before_model_call
after_model_call
before_action
after_action
before_checkpoint
after_checkpoint
before_complete
after_complete
on_suspend
on_resume
on_error
on_cancel
on_cleanup
```

### 8.6 Middleware 与 Hook

Harness 支持可组合 Middleware：

```python
class HarnessMiddleware(Protocol):
    order: int

    async def before_model(self, ctx: ModelCallContext) -> None: ...

    async def after_model(self, ctx: ModelCallContext, result: ModelResponse) -> None: ...

    async def before_tool(self, ctx: ToolCallContext) -> None: ...

    async def after_tool(self, ctx: ToolCallContext, result: ToolResult) -> None: ...
```

内置 Middleware：

- TraceMiddleware；
- BudgetMiddleware；
- PolicyMiddleware；
- RedactionMiddleware；
- RetryControllerMiddleware（仅在无 Graph 的直接 Run 中拥有业务级重试）；
- CacheMiddleware；
- EvaluationCaptureMiddleware；
- LoopDetectionMiddleware。

规则：

- Middleware 顺序固定并版本化；
- 安全 Middleware 不能被普通 Agent 配置移除；
- Middleware 失败必须由 Harness Error Boundary 处理；
- 不允许 Middleware 静默修改工具权限；
- 所有上下文修改保留变更来源。

### 8.7 Capability Registry

Harness 将能力统一为四种类型：

```text
Tool Capability       可执行函数或操作
Resource Capability   可读取的上下文资源
Prompt Capability     可复用模板
Agent Capability      可委派的远程或内部 Agent
```

统一描述：

```python
class CapabilityDescriptor:
    id: str
    name: str
    capability_type: str
    provider_type: str
    provider_id: str
    input_schema: dict | None
    output_schema: dict | None
    permissions: set[str]
    trust_level: str
    version: str
    enabled: bool
```

来源映射：

```text
Native Tool  → Tool Capability
MCP Tool     → Tool Capability
MCP Resource → Resource Capability
MCP Prompt   → Prompt Capability
A2A Agent    → Agent Capability
Skill        → 一组 Capability + Instructions + Tests
```

Registry 层级固定为：

```text
Capability Registry             Agent 唯一可见入口
├── Native Tool Provider
│   └── Native Tool Registry    仅管理本地实现
├── MCP Provider
│   └── MCP Capability Cache
├── A2A Agent Provider
└── Skill Provider
```

Tool Registry 不再作为与 Capability Registry 并列的公共目录。Agent Loop 和 AgentGraph 只能解析 `capability_id`，不能直接访问 Native Tool Registry 或 MCP Client。这使 Agent 无需了解能力来自本地代码、MCP 还是远程 Agent，也避免两份启用状态和权限元数据发生漂移。

### 8.8 Context Envelope

Harness 向 Loop 提供标准化 Context Envelope：

```python
class ContextEnvelope:
    identity: IdentityContext
    task: TaskContext
    messages: list[Message]
    memories: list[MemoryRef]
    knowledge: list[DocumentRef]
    capabilities: list[CapabilityDescriptor]
    policies: PolicySnapshot
    budgets: BudgetSnapshot
    trace: TraceContext
```

Envelope 中每项内容必须带来源、作用域、信任等级和可见范围。子 Agent 只能获得完成子任务所需的最小上下文。

### 8.9 Budget Ledger

预算维度：

```text
模型输入 Token
模型输出 Token
模型调用次数
工具调用次数
MCP/A2A 调用次数
外部服务费用
总运行时间
单步时间
最大并发
最大 Artifact 大小
```

```python
class BudgetLedger:
    async def reserve(self, resource: str, amount: Decimal) -> Reservation: ...

    async def commit(self, reservation: Reservation, actual: Decimal) -> None: ...

    async def release(self, reservation: Reservation) -> None: ...
```

模型或工具调用前先预留预算，结束后按实际使用结算，避免多个并发节点同时超支。

`BudgetLedger` 是 Root Run 唯一可写预算账本。Graph、Coordinator、AgentTask、MCP Sampling 和 A2A 调用不能维护独立余额，只能持有父级分配的 `BudgetView` 并通过 Ledger 创建 Reservation：

```text
Root Run Ledger
├── Graph Reservation
│   ├── Node Reservation
│   │   └── Agent/Model/Tool Reservation
│   └── Parallel Branch Reservation
└── Shared External Service Reservation
```

Reservation 必须带父 Reservation ID，子级实际结算与释放通过同一事务更新 Root Ledger。

### 8.10 Error Boundary

Harness 将错误分为：

| 类型 | 示例 | 处理方式 |
|---|---|---|
| Transient | 限流、网络中断 | 标记 retryable，由当前唯一 Retry Controller 决定 |
| Validation | Schema 错误 | 返回可修复 Observation |
| Policy | 权限拒绝 | 不重试，通知 Loop |
| Budget | Token 或费用耗尽 | 安全停止并汇总部分结果 |
| Dependency | MCP、A2A 不可用 | 隔离 Provider，允许重新规划 |
| Fatal | 状态损坏、版本不兼容 | 终止并保留诊断信息 |

错误必须包含 `run_id`、`step_id`、错误分类、是否可重试和安全的用户说明。

### 8.11 隔离模式

Harness 支持三种运行模式：

| 模式 | 场景 | 限制 |
|---|---|---|
| `trusted_readonly` | 只读问答 | 无写工具，较低隔离成本 |
| `sandboxed` | 代码执行和文件修改 | 独立工作区、网络受限、资源配额 |
| `external_action` | 邮件、工单、支付等 | 强审批、短期凭证、严格审计 |

模式只能提高限制，不能由 Agent 在运行中自行降级。

### 8.12 Harness 版本与快照

一次 Run 保存：

- Harness 版本；
- Loop 策略版本；
- Agent Profile 版本；
- Prompt 版本；
- Policy 快照；
- Capability 快照；
- Model Router 版本；
- Middleware 列表及顺序；
- Sandbox Profile；
- Budget 配置。

这保证历史 Run 可以解释和尽可能重放。

### 8.13 Harness 接口

```python
class AgentHarness:
    async def initialize(self, request: AgentRequest) -> HarnessSession: ...

    async def run(self, session: HarnessSession) -> RunResult: ...

    async def suspend(self, run_id: UUID, reason: SuspendReason) -> Checkpoint: ...

    async def resume(self, run_id: UUID, event: ResumeEvent) -> RunResult: ...

    async def cancel(self, run_id: UUID, reason: str) -> None: ...

    async def close(self, session: HarnessSession) -> None: ...
```

Harness 必须支持同步短任务和异步长任务，但二者共享相同的 Run、Step、Policy 和 Trace 模型。

### 8.14 Harness 数据与事件

新增表：

| 表 | 作用 |
|---|---|
| `harness_profiles` | Harness 配置版本 |
| `harness_sessions` | Run 使用的不可变运行快照 |
| `capability_snapshots` | 本次运行可见能力集合 |
| `budget_reservations` | 并发预算预留和结算 |
| `middleware_executions` | Middleware 执行和失败记录 |

事件：

```text
harness.initializing
harness.ready
harness.suspended
harness.resumed
harness.cancelled
harness.closed
capability.mounted
capability.unmounted
budget.reserved
budget.exhausted
middleware.failed
```

### 8.15 Harness MVP 验收

- Loop 不直接访问具体模型、数据库或 MCP SDK；
- 所有能力通过 Capability Registry 暴露；
- 每次 Run 绑定不可变 Harness 快照；
- Middleware 可以追踪模型和工具调用；
- Policy、Budget 和 Redaction Middleware 不可被普通配置移除；
- Run 可以暂停、恢复和取消；
- 并发节点使用预算预留，不能超过总预算；
- Sandbox 模式限制文件、网络和资源；
- Harness 错误不会泄漏密钥和内部堆栈；
- 执行轨迹可以展示 Harness、Loop 和能力版本。

---

## 9. AgentGraph 图执行引擎

### 9.1 定位

AgentGraph 是一个持久化、可恢复的图执行引擎，用于组合确定性代码、Agent Loop、工具、MCP、A2A、检索和人工审批。

它解决的问题包括：

- 哪些步骤必须按固定顺序执行；
- 哪些步骤可以并行；
- 什么条件决定下一条路径；
- 如何暂停等待用户输入；
- 如何合并多个分支的状态；
- 某一步失败后如何重试或补偿；
- 服务重启后从哪个节点继续；
- 如何对整个工作流做版本管理和评测。

### 9.2 与 Loop、Harness 的关系

```mermaid
flowchart TD
    H[Agent Harness] --> G[AgentGraph Runtime]
    G --> N1[Deterministic Node]
    G --> N2[Agent Node]
    G --> N3[Tool/MCP Node]
    G --> N4[A2A Node]
    G --> N5[Approval Node]
    N2 --> L[Agent Loop]
    L --> H
```

职责边界：

```text
Harness：统一环境、安全、资源和生命周期
Graph：节点依赖、路由、并行、持久化和补偿
Loop：AgentNode 内部的动态推理和工具使用
```

### 9.3 图模型

```python
class AgentGraphDefinition:
    id: UUID
    name: str
    version: str
    input_schema: dict
    output_schema: dict
    state_schema: dict
    nodes: list[GraphNode]
    edges: list[GraphEdge]
    entry_node: str
    terminal_nodes: list[str]
```

```python
class GraphNode:
    id: str
    node_type: str
    config: dict
    input_mapping: dict
    output_mapping: dict
    retry_policy: RetryPolicy
    timeout_seconds: int
```

```python
class GraphEdge:
    source: str
    target: str
    edge_type: str
    condition: str | None
    priority: int
```

### 9.4 节点类型

| 节点 | 用途 |
|---|---|
| `StartNode` | 校验图输入并初始化状态 |
| `AgentNode` | 在节点预算内运行 Agent Loop |
| `LLMNode` | 单次结构化模型调用 |
| `ToolNode` | 调用内部 Tool |
| `MCPNode` | 调用 MCP Tool 或读取 Resource |
| `A2ANode` | 向外部 Agent 委派任务 |
| `RetrieverNode` | 执行记忆或知识检索 |
| `CodeNode` | 执行确定性业务函数 |
| `ConditionNode` | 根据状态选择路径 |
| `ParallelNode` | 创建并行分支 |
| `JoinNode` | 等待并合并并行结果 |
| `ApprovalNode` | 暂停等待人工审批 |
| `SubgraphNode` | 调用另一个版本化 Graph |
| `EndNode` | 校验并生成最终输出 |

普通业务逻辑优先使用 `CodeNode`，不要为了“智能化”把确定性判断交给 LLM。

### 9.5 Graph State

Graph 使用显式、带 Schema 的状态：

```python
class GraphState:
    graph_run_id: UUID
    root_run_id: UUID
    input: dict
    shared: dict
    node_outputs: dict[str, ArtifactRef]
    active_nodes: set[str]
    completed_nodes: set[str]
    failed_nodes: set[str]
    budgets: BudgetSnapshot
    version: int
```

状态更新不允许节点直接覆盖整个对象，而是返回 Command：

```python
class GraphCommand:
    state_patch: list[JsonPatchOperation]
    artifacts: list[ArtifactRef]
    route: str | list[str] | None
    suspend: SuspendRequest | None
    events: list[DomainEvent]
```

Runtime 先校验 Command，再以事务方式应用，避免并发节点相互覆盖。

### 9.6 Edge 类型

```text
NORMAL       节点完成后继续
CONDITIONAL  根据条件表达式选择
ERROR        捕获指定错误
TIMEOUT      节点超时路径
APPROVED     审批通过路径
REJECTED     审批拒绝路径
LOOP         受最大次数限制的回边
FAN_OUT      启动多个分支
JOIN         汇合分支
```

条件表达式只能读取允许的 Graph State 字段，不能直接执行任意代码。

### 9.7 Graph DSL

```yaml
graph:
  name: safe-code-change
  version: 1.0.0
  entry: research

  state_schema: schemas/code-change-state.json

  nodes:
    research:
      type: agent
      agent: research-agent
      output: research_report

    plan:
      type: agent
      agent: planning-agent
      input:
        research: ${state.research_report}

    approve:
      type: approval
      summary: ${state.plan.summary}

    implement:
      type: agent
      agent: coding-agent
      sandbox: project-isolated

    test:
      type: tool
      tool: run_tests

    review:
      type: agent
      agent: review-agent

    finish:
      type: end

  edges:
    - research -> plan
    - plan -> approve
    - approve.approved -> implement
    - approve.rejected -> finish
    - implement -> test
    - test.success -> review
    - test.failure -> implement
      max_iterations: 2
    - review.accepted -> finish
    - review.revision -> implement
      max_iterations: 2
```

DSL 进入运行时前必须编译为不可变 Graph Plan。

### 9.8 编译与静态校验

Graph Compiler 检查：

- 节点 ID 唯一；
- Entry 和 Terminal 存在；
- 不存在不可达节点；
- 非 LOOP 类型不允许形成环；
- LOOP Edge 必须声明最大次数；
- 节点输入输出符合 Schema；
- 状态映射路径存在；
- Tool、MCP、A2A 和 Agent Capability 可用；
- 权限与 Sandbox Profile 合法；
- 最坏预算不超过 Graph 限额；
- Subgraph 不形成递归死循环；
- Join 的所有必需分支可达。

编译结果包含内容哈希，Graph Run 必须绑定具体版本和哈希。

### 9.9 Graph Runtime

```python
async def execute_graph(graph_run_id: UUID):
    state = await graph_store.lock_and_load(graph_run_id)

    while not state.is_terminal:
        ready_nodes = scheduler.find_ready_nodes(state)

        if not ready_nodes:
            if state.is_suspended:
                return GraphResult.suspended(state)
            raise GraphDeadlockError(state.active_nodes)

        reservations = await budget.reserve_for(ready_nodes)
        results = await execute_with_concurrency_limit(ready_nodes)

        for result in results:
            command = validate_node_result(result)
            state = await graph_store.apply_command(
                state=state,
                command=command,
                expected_version=state.version,
            )

        await checkpoint_store.save_graph(state)

    return await finalize_graph(state)
```

调度器必须使用确定性规则选择 Ready Node。模型只能通过经过校验的 `route` 建议动态路径，不能绕过 Edge 和权限约束。

### 9.10 并行与 Join

ParallelNode 创建多个独立分支，每个分支获得：

- 状态只读快照；
- 分支私有写集合；
- 独立预算；
- 独立 Checkpoint；
- 相同 Root Trace。

Join 策略：

| 策略 | 行为 |
|---|---|
| `all` | 所有分支成功后继续 |
| `all_settled` | 等待所有分支，包含失败信息 |
| `any` | 任一成功后继续并取消其他分支 |
| `quorum` | 达到指定成功数量后继续 |
| `reduce` | 使用确定性 Reducer 合并结果 |

同一状态字段发生并发写入时必须配置 Reducer，否则 Graph 编译失败。

### 9.11 Interrupt 与人工输入

节点可以返回 SuspendRequest：

```python
class SuspendRequest:
    reason: str
    input_schema: dict
    expires_at: datetime | None
    allowed_actors: list[UUID]
    resume_node: str
```

Runtime 保存 Checkpoint 后将 Graph Run 设为 `SUSPENDED`。恢复输入必须通过 Schema、身份和版本校验，然后作为事件应用，不允许直接编辑内部状态。

### 9.12 Checkpoint 与 Durable Execution

Checkpoint 时机：

- 节点开始前；
- 节点完成后；
- 产生外部副作用后；
- 进入人工等待前；
- 并行分支汇合前；
- Graph 完成前。

Graph Checkpoint 保存：

- Graph 版本和内容哈希；
- 当前 State 版本；
- 节点执行状态；
- 已提交 Artifact；
- 预算使用；
- 待处理审批；
- 幂等键；
- 事件游标。

第一版使用 PostgreSQL 实现，后续可通过 `DurableExecutionBackend` 适配专用工作流引擎。

### 9.13 重试、补偿和回滚

每个节点独立配置：

```yaml
retry:
  max_attempts: 3
  backoff: exponential
  retry_on:
    - TRANSIENT_NETWORK
    - RATE_LIMITED

compensation:
  node: revert_file_patch
```

原则：

- 模型调用可以重试，但需记录每次 Attempt；
- Graph Run 中只有 Graph Runtime 可以启动业务级节点重试；Provider、Coordinator 和 Durable Backend 不得再次包装重试；
- 有副作用节点必须幂等；
- 无法幂等的动作必须提供补偿或人工恢复说明；
- Graph 回滚不等于删除历史，而是执行补偿并记录结果；
- 补偿失败时进入 `MANUAL_RECOVERY_REQUIRED`。

### 9.14 Subgraph

SubgraphNode 调用一个独立版本化 Graph：

```text
Parent Graph
  ├── Research Subgraph
  ├── Code Change Subgraph
  └── Review Subgraph
```

Subgraph 具有独立输入、输出、预算和 Checkpoint，但继承父级身份、权限上限和 Root Trace。父 Graph 只能读取 Subgraph 声明的输出 Artifact，不能访问其私有中间状态。

### 9.15 动态路由

ConditionNode 可以使用：

- 确定性表达式；
- 规则引擎；
- 分类模型；
- 单次结构化 LLM 决策。

LLM 路由输出必须限制为预定义 Edge：

```json
{
  "route": "needs_revision",
  "reason_summary": "测试失败且错误位于本次修改区域"
}
```

如果输出不是允许路径，Runtime 返回验证错误，不允许模型动态构造任意节点 ID。

### 9.16 Graph 版本与迁移

已启动 Graph Run 默认继续使用原版本。发布新版本时：

- 新 Run 使用新版本；
- 旧 Run 继续旧版本；
- 严重安全问题可以暂停旧版本；
- 迁移必须提供显式 State Migration；
- 迁移前保存旧 Checkpoint；
- 迁移后运行 Schema 和可达性验证；
- 失败时回到旧版本。

### 9.17 与多智能体的关系

AgentGraph 是多智能体的执行底座之一：

```text
Coordinator 生成或选择 Graph Template
  → Graph Runtime 执行任务依赖
  → AgentNode 启动专业 Agent Loop
  → Task Board 映射节点和任务状态
  → Artifact 作为节点输出传递
  → Review Agent 决定预定义修订路径
```

不要求所有多智能体任务都动态生成图。生产环境优先使用经过评测的 Graph Template，只有低风险探索任务才允许受限动态拆分。

动态拆分通过 `DynamicTaskGroupNode` 完成。Coordinator 只能生成 Graph Fragment Candidate；候选经过相同的 Schema、DAG、权限、预算、节点白名单和最大深度检查后，编译成带内容哈希的 Ephemeral Subgraph Version。原 Graph Version 与已经运行的节点保持不变。

### 9.18 Graph 数据模型

新增表：

| 表 | 作用 |
|---|---|
| `graph_definitions` | Graph 名称和元数据 |
| `graph_versions` | 不可变 DSL、编译结果和内容哈希 |
| `graph_runs` | 一次 Graph 执行 |
| `graph_node_runs` | 节点执行状态和 Attempt |
| `graph_edges` | 编译后的边定义 |
| `graph_checkpoints` | 状态快照和事件游标 |
| `graph_state_events` | 追加式状态变更 |

```sql
CREATE TABLE graph_node_runs (
    id UUID PRIMARY KEY,
    graph_run_id UUID NOT NULL,
    node_id VARCHAR(128) NOT NULL,
    attempt INTEGER NOT NULL,
    status VARCHAR(32) NOT NULL,
    input_artifacts JSONB NOT NULL DEFAULT '[]',
    output_artifacts JSONB NOT NULL DEFAULT '[]',
    error_code VARCHAR(64),
    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    UNIQUE (graph_run_id, node_id, attempt)
);
```

### 9.19 Graph API 与事件

```text
POST   /graphs
GET    /graphs
GET    /graphs/{graph_id}
POST   /graphs/{graph_id}/versions
POST   /graphs/{graph_id}/validate
POST   /graphs/{graph_id}/runs
GET    /graph-runs/{graph_run_id}
GET    /graph-runs/{graph_run_id}/nodes
GET    /graph-runs/{graph_run_id}/state
POST   /graph-runs/{graph_run_id}/resume
POST   /graph-runs/{graph_run_id}/cancel
POST   /graph-runs/{graph_run_id}/retry-node
```

事件：

```text
graph.compiled
graph.started
graph.suspended
graph.resumed
graph.completed
graph.failed
node.ready
node.started
node.suspended
node.completed
node.failed
node.retrying
branch.started
branch.joined
compensation.started
compensation.completed
```

### 9.20 Graph 可视化

前端展示：

- Graph 定义图；
- 当前活动节点；
- 节点状态和执行时间；
- 条件选择结果；
- 并行分支；
- 输入输出 Artifact；
- Token、费用和工具调用；
- Checkpoint；
- 重试和补偿路径；
- 与 Root Run Trace 的关联。

支持以历史事件重放 Graph 状态，但重放页面不能再次触发副作用。

### 9.21 Graph 评测

| 指标 | 说明 |
|---|---|
| Graph Completion Rate | 图执行完成率 |
| Node Success Rate | 各节点成功率 |
| Routing Accuracy | 条件和模型路由正确率 |
| Recovery Success Rate | 故障恢复成功率 |
| Duplicate Side Effect Rate | 重复副作用比例，目标为零 |
| Compensation Success Rate | 补偿成功率 |
| Critical Path Latency | 关键路径耗时 |
| Parallel Efficiency | 并行相对串行的收益 |
| Graph Cost | 单次完整执行成本 |
| Human Wait Time | 人工输入等待时间 |

### 9.22 AgentGraph MVP 验收

- 支持 Agent、Tool、MCP、Condition、Parallel、Join、Approval 和 End 节点；
- Graph DSL 可以编译和静态校验；
- 普通环被拒绝，显式 LOOP Edge 有最大次数；
- 节点输入输出通过 Schema 校验；
- 支持并行分支和确定性 Reducer；
- Graph 可以暂停、恢复和取消；
- 服务重启后从 Checkpoint 继续；
- 节点重试不会重复副作用；
- 支持至少一种补偿流程；
- Graph 与节点版本完整可追踪；
- UI 能展示图状态和执行路径；
- 能使用 AgentNode 运行现有 Agent Loop。

---

## 10. 核心领域对象

### 10.1 Agent

```python
class Agent:
    id: UUID
    name: str
    description: str
    system_prompt: str
    prompt_version: str
    model_profile_id: UUID
    enabled_tools: list[str]
    memory_policy: MemoryPolicy
    max_steps: int = 12
    max_input_tokens: int = 24_000
    max_output_tokens: int = 4_000
    timeout_seconds: int = 300
    status: AgentStatus
```

### 10.2 RunState

```python
class RunState:
    run_id: UUID
    thread_id: UUID
    agent_id: UUID
    harness_session_id: UUID
    graph_run_id: UUID | None
    user_id: UUID
    project_id: UUID | None
    status: RunStatus
    input: str
    step_count: int
    token_usage: TokenUsage
    observations: list[Observation]
    pending_approval_id: UUID | None
    checkpoint_version: int
```

`RunState.status` 由 Run Manager 根据 Harness 与 Graph 终态更新；GraphNodeRun、AgentTask 或 Tool Attempt 不得直接把 Root Run 标记为完成。

### 10.3 AgentDecision

```python
class AgentDecision:
    final_answer: str | None
    tool_calls: list[ToolCall]
    task_complete: bool
```

生产日志中不要求模型输出冗长的隐藏推理过程，只记录可观察的决策摘要、工具请求和结果。

---

## 11. 模型适配层

### 11.1 接口

```python
class LLMProvider(Protocol):
    async def generate(
        self,
        messages: list[Message],
        tools: list[ToolSchema],
        response_schema: type | None = None,
        timeout_seconds: int = 60,
    ) -> ModelResponse: ...
```

### 11.2 统一返回结构

```python
class ModelResponse:
    content: str | None
    tool_calls: list[ToolCall]
    finish_reason: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: int
    raw_response_id: str | None
```

### 11.3 Provider 实现

第一版实现：

- `OpenAIProvider` 或其他兼容服务；
- `MockProvider`，用于单元测试和固定流程测试。

后续可以增加：

- 本地模型 Provider；
- 路由 Provider，根据任务复杂度选择模型；
- Fallback Provider，主模型失败后切换备用模型。

### 11.4 重试规则

模型 Provider 不拥有业务级重试。它负责一次逻辑请求，并将错误规范化为 `retryable`、`retry_after` 和错误分类。只有连接尚未建立、且确认请求未到达服务端时，Provider 可以进行最多一次透明传输重试。

业务级重试由 Harness Retry Controller 或 Graph Node Retry Policy 统一决定。可重试错误包括：

- 网络超时；
- 限流；
- 临时服务错误；
- 单次结构化输出无法解析。

不应自动无限重试：

- 权限失败；
- 请求内容非法；
- 预算耗尽；
- 连续结构化输出失败；
- 用户主动取消。

每次 Attempt 都消耗统一预算并记录：

```text
root_run_id
node_run_id
logical_call_id
attempt_number
provider_request_id
idempotency_key
```

同一次逻辑调用只能有一个业务级重试所有者：Graph 中由 Graph Runtime 负责；没有 Graph 的直接 Agent Run 由 Harness 负责。禁止 Provider、Middleware、Scheduler 和 Durable Backend 同时嵌套业务重试。

---

## 12. Native 工具系统

本章定义本地 Tool Provider。Native Tool Registry 只管理本地工具实现，并把规范化能力注册到 Harness Capability Registry；Agent 不直接查询该内部 Registry。

### 12.1 工具接口

```python
class Tool(Protocol):
    name: str
    description: str
    permissions: set[ToolPermission]
    timeout_seconds: int
    idempotent: bool

    def input_schema(self) -> dict: ...

    async def execute(self, context: ToolContext, arguments: dict) -> ToolResult: ...
```

### 12.2 权限等级

| 权限 | 说明 | 默认策略 |
|---|---|---|
| `READ` | 读取数据 | 在授权作用域内自动允许 |
| `WRITE` | 修改文件或数据 | 请求批准 |
| `EXECUTE` | 执行项目代码、测试或子进程 | 强制沙箱，按配置批准 |
| `NETWORK` | 访问网络 | 域名和协议白名单 |
| `EXTERNAL` | 向外部服务发送数据或消息 | 请求批准 |
| `DESTRUCTIVE` | 删除、覆盖、发布 | 强制批准 |

### 12.3 初始工具集

| 工具 | 功能 | 权限 |
|---|---|---|
| `search_files` | 搜索项目文件 | READ |
| `read_file` | 读取允许目录中的文件 | READ |
| `get_project_structure` | 获取项目目录摘要 | READ |
| `search_knowledge` | 查询知识库 | READ |
| `calculator` | 执行受限计算 | READ |
| `run_tests` | 在沙箱运行允许的测试命令 | EXECUTE |
| `write_file` | 创建或修改文件 | WRITE |
| `delete_file` | 删除文件 | WRITE + DESTRUCTIVE |
| `http_request` | 调用允许的外部接口 | NETWORK + EXTERNAL |

`run_tests` 会执行项目代码，可能写文件、访问数据库、启动子进程或尝试联网，因此不能视为只读工具。默认要求隔离工作区、禁用网络、限制 CPU/内存/时间，并把持久化变更限制在临时层。

### 12.4 参数校验

工具调用前必须：

1. 使用 JSON Schema 或 Pydantic 校验参数；
2. 规范化路径和 URL；
3. 检查工作目录边界；
4. 检查参数大小；
5. 检查超时；
6. 为有副作用的调用生成幂等键。

### 12.5 工具结果

```python
class ToolResult:
    success: bool
    data: dict | list | str | None
    error_code: str | None
    error_message: str | None
    retryable: bool
    metadata: dict
```

工具内部异常不能原样暴露给模型和前端。框架负责转换为稳定错误码，同时将完整堆栈保存到受保护日志。

---

## 13. MCP 集成层

### 13.1 定位与边界

MCP 集成层负责把外部 MCP Server 暴露的能力安全地接入 AgentForge。它不是另一套独立工具执行逻辑，而是 Capability Registry 下的 Provider 与适配器。

```text
Agent Runtime
    ↓
Capability Registry
    ├── Native Tool Provider
    └── MCP Provider / Tool Adapter
            ↓
       MCP Client Manager
            ├── Local MCP Server（stdio）
            └── Remote MCP Server（Streamable HTTP）
```

设计目标：

- 支持发现和调用 MCP Tools；
- 支持读取 MCP Resources；
- 支持获取 MCP Prompts；
- 将 MCP 权限统一映射到框架策略引擎；
- 隔离不同 MCP Server 的凭据、工作区和故障；
- 记录能力发现、调用、授权和失败轨迹；
- 通过协议版本协商保持兼容性。

### 13.2 MCP 核心组件

| 组件 | 职责 |
|---|---|
| `MCPServerRegistry` | 保存 Server 配置、信任级别和启用状态 |
| `MCPClientManager` | 建立连接、协商能力、健康检查和关闭连接 |
| `MCPCapabilityCache` | 缓存 Tools、Resources、Prompts 及版本信息 |
| `MCPToolAdapter` | 将 MCP Tool 映射为内部 Tool |
| `MCPResourceProvider` | 读取和规范化 MCP Resource |
| `MCPPromptProvider` | 获取模板并转换为内部 Prompt 资源 |
| `MCPPolicyMapper` | 将 Server、Tool 和参数映射到权限策略 |
| `MCPResultNormalizer` | 将 MCP 内容块转换为内部 ToolResult |
| `MCPAuditLogger` | 记录连接、发现、调用和安全事件 |

### 13.3 Server 配置

本地 Server 示例：

```yaml
id: local-files
name: Local Files MCP
transport: stdio
command: python
args:
  - -m
  - project_mcp_server
workspace_roots:
  - /workspace/project
trust_level: trusted-local
enabled_capabilities:
  - tools
  - resources
auto_start: true
```

远程 Server 示例：

```yaml
id: issue-tracker
name: Issue Tracker MCP
transport: streamable_http
endpoint: https://example.internal/mcp
auth_profile_id: auth_issue_tracker
trust_level: trusted-remote
enabled_capabilities:
  - tools
  - resources
  - prompts
connect_timeout_seconds: 10
request_timeout_seconds: 60
```

敏感凭据只能通过 `auth_profile_id` 引用，不能写入普通配置、数据库 JSON 或模型上下文。

### 13.4 连接生命周期

```mermaid
stateDiagram-v2
    [*] --> DISABLED
    DISABLED --> CONNECTING: enable
    CONNECTING --> NEGOTIATING: transport ready
    NEGOTIATING --> READY: capabilities accepted
    CONNECTING --> UNHEALTHY: failed
    NEGOTIATING --> UNHEALTHY: incompatible
    READY --> DEGRADED: partial failure
    DEGRADED --> READY: recovered
    READY --> UNHEALTHY: connection lost
    UNHEALTHY --> CONNECTING: retry
    READY --> DISABLED: disable
    UNHEALTHY --> DISABLED: disable
```

连接流程：

1. 从 Registry 读取 Server 配置；
2. 创建 stdio 或 Streamable HTTP Transport；
3. 完成初始化和协议版本协商；
4. 记录客户端与服务端能力；
5. 获取启用的 Tools、Resources 和 Prompts；
6. 对 Schema 做校验与规范化；
7. 将能力注册到内部 Registry；
8. 定期检查能力变化和健康状态；
9. 断开时撤销对应能力，不影响其他 Server。

实现必须固定并记录已协商的协议版本。不能假设所有 MCP Server 都支持相同能力，也不能依赖未经协商的可选特性。

### 13.5 Transport 策略

| Transport | 使用场景 | 安全要求 |
|---|---|---|
| `stdio` | 本地进程、开发工具、IDE 集成 | 命令白名单、环境变量过滤、工作目录限制 |
| `Streamable HTTP` | 远程服务、共享集成 | TLS、认证、请求大小限制、域名白名单 |
| Legacy SSE | 兼容旧 Server | 默认关闭，仅显式配置时启用 |

远程新接入优先使用 Streamable HTTP，本地子进程优先使用 stdio。Transport 只负责通信，权限判断仍由 AgentForge 的 Policy Engine 完成。

### 13.6 能力发现

能力发现结果保存：

```python
class MCPCapabilitySnapshot:
    server_id: UUID
    protocol_version: str
    server_name: str
    server_version: str | None
    capabilities: dict
    tools: list[dict]
    resources: list[dict]
    prompts: list[dict]
    content_hash: str
    discovered_at: datetime
    expires_at: datetime | None
```

处理规则：

- 列表结果按 Server 提供的缓存元数据或本地策略缓存；
- Server 通知能力变化时使缓存失效；
- Schema 变化后生成新快照，不原地覆盖；
- 无法解析的 Tool 不注册，但不阻塞其他能力；
- 能力名称和描述属于外部数据，必须视为不可信内容；
- 每次 Run 保存实际使用的快照 ID，保证可重放。

Harness 保存的是不可变能力描述快照，远程 Server 的实时可用状态在调用前单独检查。若 Tool Schema、权限映射或协议版本与 Run 绑定的快照不一致：

```text
返回 CAPABILITY_DRIFT
→ 不按新 Schema 自动执行
→ 保留旧快照和差异证据
→ Agent 重新规划或等待用户处理
→ 新能力快照只对新 Run 生效
```

仅健康状态变化且 Schema 未变化时，可以在同一 Run 中重新连接；任何可能改变参数或副作用范围的变化都必须创建新能力版本。

### 13.7 Tool 适配

MCP Tool 在内部注册为带命名空间的工具：

```text
mcp.{server_id}.{tool_name}
```

例如：

```text
mcp.github.search_issues
mcp.database.query
```

适配器：

```python
class MCPToolAdapter(Tool):
    def __init__(self, server, remote_tool, policy):
        self.name = f"mcp.{server.slug}.{remote_tool.name}"
        self.description = sanitize(remote_tool.description)
        self.permissions = policy.map_permissions(remote_tool)
        self.remote_schema = remote_tool.input_schema

    async def execute(self, context, arguments):
        validated = validate(arguments, self.remote_schema)
        raw = await mcp_client.call_tool(
            server_id=self.server.id,
            name=self.remote_name,
            arguments=validated,
        )
        return normalize_mcp_result(raw)
```

映射时必须处理：

- 工具重名；
- 非法或过大的 Schema；
- 不支持的 JSON Schema 特性；
- 二进制、文本、图片和嵌入 Resource 等内容块；
- Server 返回的错误状态；
- 工具结果截断和对象存储；
- 调用取消与超时；
- 进度事件；
- 幂等键和副作用等级。

MCP Server 声明的描述不能决定最终权限。管理员或本地策略必须明确指定该 Server 和 Tool 的权限等级。

### 13.8 Resources

MCP Resources 作为外部知识源接入 Context Engine，而不是直接当作系统提示。

处理流程：

```text
Resource URI
  → 权限检查
  → MCP read resource
  → 类型与大小校验
  → 内容哈希和来源标记
  → 必要时分块
  → 加入临时上下文或 RAG 索引
```

每个 Resource 记录：

- Server ID；
- URI；
- MIME Type；
- 内容哈希；
- 读取时间；
- 信任等级；
- 是否允许持久化；
- 数据敏感级别。

默认情况下，动态 Resource 只用于当前 Run，不自动写入长期知识库。

### 13.9 Prompts

MCP Prompt 属于用户或应用选择的模板，不能替换不可变系统安全规则。

Prompt 接入流程：

1. 用户或应用选择 MCP Prompt；
2. 校验 Prompt 参数；
3. 从 Server 获取模板内容；
4. 标记来源和信任级别；
5. 将其放入任务提示层；
6. 系统安全层始终保持更高优先级。

MCP Prompt 版本或内容变化时，需要生成新版本记录，以便评测和重放。

### 13.10 可选客户端能力

如果接入的 MCP Server 请求客户端侧能力，应单独进行策略判断：

- Sampling：Server 请求客户端进行模型调用；
- Elicitation：Server 请求用户补充结构化信息；
- Roots：Server 请求查看客户端允许的工作根目录；
- Tasks：Server 暴露可恢复的长任务能力；
- Logging、Progress 和 Cancellation：运行信息与控制。

默认策略：

```text
Sampling      默认拒绝，显式开启并限制模型与预算
Elicitation   转换为用户可见的输入请求，禁止索取敏感密钥
Roots         只返回已授权的项目根目录
Tasks         映射到内部 Run/Step，不允许绕过 Checkpoint
Logging       脱敏后记录
Progress      转换为内部实时事件
Cancellation  与 Run 取消信号双向传播
```

### 13.11 MCP 安全模型

每个 MCP Server 需要配置：

- 所有者；
- 信任等级；
- 允许的项目；
- 允许的能力；
- Tool 权限覆盖规则；
- 网络访问范围；
- 工作区 Roots；
- 凭据配置；
- 数据保留策略。

必须防御：

- 恶意 Tool 描述进行提示注入；
- Server 动态修改 Schema 以扩大权限；
- 本地 stdio Server 读取未授权环境变量；
- 远程 Server 将用户数据发送到其他服务；
- Resource URI 越权；
- Tool 返回超大内容耗尽上下文；
- Sampling 导致无限递归模型调用；
- MCP Server 与 Agent 相互递归调用形成循环。

递归调用必须携带调用链：

```text
trace_id → run_id → step_id → mcp_server_id → request_id
```

超过最大嵌套深度时立即终止。

### 13.12 MCP 数据模型

新增表：

| 表 | 作用 |
|---|---|
| `mcp_servers` | Server 配置、Transport 和信任等级 |
| `mcp_auth_profiles` | 凭据引用和授权状态，不保存日志明文 |
| `mcp_capability_snapshots` | 能力发现快照 |
| `mcp_tool_policies` | Tool 权限映射与覆盖 |
| `mcp_calls` | MCP 请求、结果和耗时 |

```sql
CREATE TABLE mcp_servers (
    id UUID PRIMARY KEY,
    owner_id UUID NOT NULL,
    name VARCHAR(128) NOT NULL,
    slug VARCHAR(64) NOT NULL UNIQUE,
    transport VARCHAR(32) NOT NULL,
    endpoint TEXT,
    command_config JSONB,
    auth_profile_id UUID,
    trust_level VARCHAR(32) NOT NULL,
    enabled_capabilities JSONB NOT NULL,
    status VARCHAR(32) NOT NULL,
    protocol_version VARCHAR(32),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
```

### 13.13 MCP API 与事件

```text
POST   /mcp/servers
GET    /mcp/servers
GET    /mcp/servers/{server_id}
PATCH  /mcp/servers/{server_id}
DELETE /mcp/servers/{server_id}
POST   /mcp/servers/{server_id}/connect
POST   /mcp/servers/{server_id}/disconnect
POST   /mcp/servers/{server_id}/refresh
GET    /mcp/servers/{server_id}/capabilities
GET    /mcp/servers/{server_id}/tools
GET    /mcp/servers/{server_id}/resources
GET    /mcp/servers/{server_id}/prompts
```

实时事件：

```text
mcp.server.connecting
mcp.server.ready
mcp.server.degraded
mcp.server.disconnected
mcp.capabilities.changed
mcp.call.started
mcp.call.progress
mcp.call.completed
mcp.call.failed
```

### 13.14 MCP MVP 验收

- 能连接一个 stdio Server 和一个 Streamable HTTP Server；
- 能发现并调用 Tools；
- 能读取 Resources；
- 能获取 Prompts；
- MCP Tool 经过统一 Policy Engine；
- 高风险 MCP Tool 必须人工批准；
- Server 断开不会导致整个 Agent Runtime 崩溃；
- Tool 名称冲突能够通过命名空间解决；
- 调用超时、取消和错误可以正确传播；
- 能在执行轨迹中查看 Server、Tool、参数摘要、耗时和结果；
- 协议版本和能力快照可以追踪。

### 13.15 规范兼容原则

MCP 仍在演进，工程实现应：

- 固定经过测试的协议版本与 SDK 版本；
- 依靠能力协商，而不是假设所有功能存在；
- 为新旧 Server 保留兼容测试；
- 将可选和实验性能力置于 Feature Flag 后；
- 升级协议前运行 MCP 合约测试与 Agent 回归评测。

规范参考：

- [MCP Specification](https://modelcontextprotocol.io/specification/)
- [MCP Server Primitives](https://modelcontextprotocol.io/specification/draft/server/)
- [MCP TypeScript SDK](https://ts.sdk.modelcontextprotocol.io/)

---

## 14. 多智能体协作系统

### 14.1 设计原则

多智能体不是让多个模型自由聊天，而是把一个复杂任务拆成可追踪、可验证、可控制的子任务。

基本原则：

1. 使用显式 Coordinator 管理任务；
2. 每个 Agent 只负责清晰、有限的角色；
3. Agent 之间通过结构化任务和结果通信；
4. 共享状态写入统一 Task Board；
5. 权限不会因任务委派而扩大；
6. 父任务控制总预算、取消和完成条件；
7. Reviewer 与执行 Agent 分离；
8. 所有委派关系和消息可以追踪。

### 14.2 总体架构

```mermaid
flowchart TD
    U[User] --> C[Coordinator]
    C --> GC[Graph Fragment Compiler]
    GC --> G[AgentGraph Runtime / Scheduler]
    G --> TB[Task Board Projection]

    G --> RA[Research Agent Node]
    G --> CA[Coding Agent Node]
    G --> TA[Test Agent Node]
    G --> RVA[Review Agent Node]

    RA --> CR[Capability Registry]
    CA --> CR
    TA --> CR
    RVA --> CR
    CR --> NT[Native Tools]
    CR --> MT[MCP Tools]

    RA --> PM[Private Memory]
    CA --> PM
    TA --> PM
    RVA --> PM
    TB --> SM[Shared Project Memory]

    RA --> EB[Event Bus]
    CA --> EB
    TA --> EB
    RVA --> EB
    EB --> C
```

### 14.3 推荐角色

| Agent | 职责 | 默认工具权限 |
|---|---|---|
| Coordinator | 理解目标、拆分任务、提出预算分配、汇总结果 | 不直接写文件 |
| Research Agent | 搜索文档、代码和外部资料 | READ；外部检索另需 NETWORK |
| Planning Agent | 输出实施计划、依赖和风险 | READ |
| Coding Agent | 在批准后修改代码 | READ + WRITE |
| Test Agent | 运行测试并分析失败 | READ + EXECUTE；强制沙箱 |
| Review Agent | 独立检查正确性、安全和引用 | READ |

第一版建议实现 Coordinator、Research Agent、Coding Agent 和 Review Agent。角色应由配置定义，而不是硬编码到调度器。

### 14.4 Agent 定义

```python
class AgentProfile:
    id: UUID
    role: str
    description: str
    system_prompt_version: str
    model_profile_id: UUID
    allowed_tools: list[str]
    allowed_delegates: list[UUID]
    memory_scope: str
    max_steps: int
    token_budget: int
    concurrency_limit: int
```

Agent 只能将任务委派给 `allowed_delegates` 中的角色。子 Agent 不能自行扩大委派范围。

### 14.5 Task Board 投影

所有协作状态由 Graph Event Log 和 GraphNodeRun 产生，Task Board 是面向 Coordinator、Agent 和 UI 的只读投影：

```python
class AgentTask:
    id: UUID
    graph_node_run_id: UUID
    parent_task_id: UUID | None
    root_run_id: UUID
    assigned_agent_id: UUID | None
    title: str
    objective: str
    input_artifacts: list[ArtifactRef]
    expected_output_schema: dict
    dependencies: list[UUID]
    status: TaskStatus  # 由 GraphNodeRun.status 映射，不可独立修改
    priority: int
    token_budget: int
    deadline: datetime | None
    version: int
```

任务状态：

```text
CREATED
BLOCKED
READY
ASSIGNED
RUNNING
WAITING_APPROVAL
COMPLETED
FAILED
CANCELLED
```

只有 LangGraph Runtime 可以推进 Graph 节点状态。依赖完成后，GraphNodeRun 从 `BLOCKED` 变为 `READY`，Task Board 随事件更新。Coordinator、Agent、Celery 和 UI 不得直接修改 `AgentTask.status`。

### 14.6 任务拆分

Coordinator 输出结构化计划：

```json
{
  "goal": "重构认证模块并验证行为不变",
  "tasks": [
    {
      "client_id": "research-auth",
      "role": "research",
      "objective": "分析认证流程和相关约束",
      "dependencies": [],
      "output_schema": "ResearchReport"
    },
    {
      "client_id": "implement-auth",
      "role": "coding",
      "objective": "根据研究结果实现重构",
      "dependencies": ["research-auth"],
      "output_schema": "CodeChangeReport"
    },
    {
      "client_id": "review-auth",
      "role": "review",
      "objective": "审查改动和测试结果",
      "dependencies": ["implement-auth"],
      "output_schema": "ReviewReport"
    }
  ]
}
```

Coordinator 的输出不是可直接调度的任务图，而是 `Dynamic Graph Fragment Candidate`。候选必须先经过 Graph Compiler：

- 是否存在循环依赖；
- 是否超过最大子任务数量；
- 角色是否合法；
- 预算总和是否超出父任务；
- 输出 Schema 是否有效；
- 是否包含未经授权的写操作。

通过后创建不可变的临时 Graph Version：

```text
Coordinator Plan
→ Graph Fragment Candidate
→ Schema / DAG / Permission / Budget Validation
→ Ephemeral Graph Version + Content Hash
→ LangGraph Runtime
```

正在运行的 Graph 不允许原地增加或删除节点。需要继续拆分时，由预定义 `DynamicTaskGroupNode` 创建受限 Subgraph。生产高风险流程只允许使用预先发布的 Graph Template。

### 14.7 协作模式

#### 顺序流水线

```text
Research → Plan → Implement → Test → Review
```

适用于代码修改和严格依赖任务。

#### Fan-out / Fan-in

```text
                 ┌→ Research A ─┐
Coordinator ─────┼→ Research B ─┼→ Synthesizer
                 └→ Research C ─┘
```

适用于并行调查多个模块。Coordinator 必须设置最大并发和总预算。

#### Reviewer 模式

```text
Executor → Reviewer → Accept / Revision Task
```

Reviewer 不直接修改 Executor 输出，只提交结构化问题和结论，避免角色混淆。

#### Handoff 模式

当前 Agent 将任务所有权完整移交给另一个 Agent。Handoff 必须包含目标、上下文摘要、已完成步骤、未解决问题、预算和权限。

第一版不实现无限制的 Agent-to-Agent 自由对话和动态角色生成。

### 14.8 消息协议

Agent 间消息采用结构化 Envelope：

```python
class AgentMessage:
    id: UUID
    root_run_id: UUID
    task_id: UUID
    sender_agent_id: UUID
    recipient_agent_id: UUID
    message_type: str
    payload: dict
    artifact_refs: list[ArtifactRef]
    correlation_id: UUID
    causation_id: UUID | None
    created_at: datetime
```

消息类型：

```text
TASK_ASSIGNED
TASK_ACCEPTED
PROGRESS
RESULT
QUESTION
REVISION_REQUESTED
APPROVAL_REQUIRED
FAILED
CANCELLED
```

消息内容属于任务数据，不得被解释为系统级指令。接收 Agent 只接受协议中允许的消息类型和字段。

### 14.9 Artifact 传递

Agent 不应通过超长消息复制整个文件或报告，而应传递 Artifact 引用：

```python
class ArtifactRef:
    id: UUID
    artifact_type: str
    uri: str
    content_hash: str
    created_by_agent_id: UUID
    access_scope: str
    immutable: bool
```

常见 Artifact：

- 研究报告；
- 实施计划；
- 代码补丁；
- 测试报告；
- Review 结果；
- RAG 引用集合；
- 工具执行输出。

关键交付物应设置为不可变，并通过新版本替代，保证审计和重放。

### 14.10 共享记忆与私有记忆

```text
Agent 私有工作记忆
    只对当前 Agent 和当前子任务可见

Root Run 共享状态
    对同一协作任务中的 Agent 可见

Project 共享记忆
    经验证后写入，跨会话复用

User 全局记忆
    只保存用户级偏好和明确事实
```

子 Agent 不能直接把自己的推测写入共享长期记忆。写入流程：

```text
子 Agent 提交候选
  → Coordinator 检查任务相关性
  → Memory Writer 检查来源、冲突和敏感性
  → 必要时用户确认
  → 写入共享记忆
```

### 14.11 调度视图与 Agent 分配

多智能体不再拥有独立 Agent Scheduler。唯一节点编排器是 LangGraph Runtime；多智能体层提供角色匹配和任务分配策略：

- LangGraph Runtime 找出依赖已满足的节点；
- 检查目标 Agent 并发限制；
- 创建版本化 NodeExecution attempt；
- 传播取消和超时；
- Graph Runtime 根据策略创建新 Attempt；
- 汇总资源消耗；
- 防止重复调度；
- 检测任务图死锁。

调度优先级可采用：

```text
priority_score =
    explicit_priority
  + critical_path_weight
  + waiting_time_weight
  - estimated_cost_penalty
```

第一版由 LangGraph Runtime 推进 Graph 内节点；Celery + Redis 只投递整个 Graph Run、索引和评测任务，不参与节点编排。两者是不同层级，不构成第二套 Agent 调度器。

### 14.12 预算控制

预算在 Harness `BudgetLedger` 中形成层级 Reservation，多智能体层只持有只读 `BudgetView`：

```text
Root Run 总预算
  ├── Agent 预算
  │     └── Task 预算
  └── 共享工具和 MCP 调用预算
```

规则：

- 子任务预算总和不能超过 Root Run 剩余预算；
- Coordinator 必须预留最终汇总预算；
- 子 Agent 达到预算后返回部分结果，不得自行申请无限追加；
- Fan-out 数量和并发数必须有上限；
- 外部付费工具单独配置金额预算；
- Sampling 或嵌套 MCP 调用计入发起 Agent 预算。

Coordinator 的“分配预算”实际创建子 Reservation，不能直接修改 Root Run 余额。

### 14.13 权限继承

子 Agent 的有效权限为以下集合的交集：

```text
用户权限
∩ 项目权限
∩ 父 Run 权限
∩ Agent Profile 权限
∩ 当前 Task 权限
∩ Tool 或 MCP Policy
```

委派永远不能扩大权限。Coordinator 可以减少子任务权限，但不能授予自己原本没有的权限。

审批绑定具体子任务和工具调用。父任务对某个文件的写入批准，不能自动授权其他子 Agent 修改不同文件。

### 14.14 冲突处理

常见冲突：

- 两个 Coding Agent 修改同一文件；
- 两个 Research Agent 得出不同事实；
- Agent 对任务完成状态判断不同；
- Reviewer 与 Executor 对正确性有分歧；
- 多个 Agent 同时更新共享记忆。

处理策略：

```text
代码冲突      使用独立工作区/分支，合并前检测冲突
事实冲突      保留来源和置信度，交给 Coordinator 或用户裁决
状态冲突      使用版本号和乐观锁
Review 分歧   创建明确 Revision Task，不在消息中无限争论
记忆冲突      使用现有 supersedes/disputed 机制
```

同一任务最多允许两轮 Revision。超过后交给用户或将任务标记为需要人工处理。

### 14.15 完成与汇总

Coordinator 不能仅凭子 Agent 声称成功就完成根任务。完成前必须检查：

- 所有必要任务是否完成；
- 关键 Artifact 是否存在；
- 测试是否执行并通过；
- Reviewer 是否接受结果；
- 引用是否有效；
- 是否存在等待审批或未解决冲突；
- 总预算是否正确结算。

最终回答应区分：

- 已完成内容；
- 验证证据；
- 未完成或未验证内容；
- 使用的 Agent 和关键工具；
- 需要用户决定的问题。

### 14.16 故障处理

| 故障 | 处理 |
|---|---|
| 子 Agent 超时 | 取消租约，按策略重试或重新分配 |
| 子 Agent 崩溃 | 从 Checkpoint 恢复 |
| 工具不可用 | 返回失败 Observation，允许重新规划 |
| 依赖任务失败 | 下游任务保持 BLOCKED |
| Coordinator 失败 | 从 Root Run Checkpoint 恢复 |
| Reviewer 拒绝 | 创建 Revision Task |
| 全局预算耗尽 | 停止新任务，汇总部分结果 |
| 用户取消 | 向所有活动子任务传播取消信号 |

重试必须使用同一任务 ID 和新的 Attempt ID，避免把一次任务重复计算为多个独立结果。

### 14.17 多智能体数据模型

新增表：

| 表 | 作用 |
|---|---|
| `agent_profiles` | 角色、模型、工具和预算配置 |
| `agent_tasks` | GraphNodeRun 的多智能体业务投影 |
| `agent_task_dependencies` | Graph Edge 的只读任务依赖投影 |
| `agent_messages` | 结构化 Agent 消息 |
| `artifacts` | Agent 交付物与版本 |
| `agent_task_attempts` | 执行尝试、租约和 Checkpoint |

```sql
CREATE TABLE agent_tasks (
    id UUID PRIMARY KEY,
    root_run_id UUID NOT NULL,
    graph_node_run_id UUID NOT NULL UNIQUE,
    parent_task_id UUID,
    assigned_agent_id UUID,
    title TEXT NOT NULL,
    objective TEXT NOT NULL,
    expected_output_schema JSONB,
    status VARCHAR(32) NOT NULL, -- GraphNodeRun 状态的物化投影
    priority INTEGER NOT NULL DEFAULT 0,
    token_budget INTEGER NOT NULL,
    token_used INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
```

### 14.18 多智能体 API 与事件

```text
GET  /runs/{run_id}/task-graph
GET  /runs/{run_id}/agents
GET  /agent-tasks/{task_id}
GET  /agent-tasks/{task_id}/messages
POST /agent-tasks/{task_id}/cancel
POST /agent-tasks/{task_id}/retry
POST /agent-tasks/{task_id}/reassign
GET  /artifacts/{artifact_id}
```

实时事件：

```text
agent.delegated
agent.started
agent.progress
agent.question
agent.completed
agent.failed
task.created
task.blocked
task.ready
task.completed
artifact.created
review.revision_requested
coordination.completed
```

### 14.19 多智能体评测

除了单 Agent 指标，还需要评估：

| 指标 | 说明 |
|---|---|
| Decomposition Accuracy | 子任务拆分是否正确 |
| Delegation Accuracy | 是否分配给合适角色 |
| Dependency Validity | 依赖图是否正确且无环 |
| Coordination Overhead | 协作增加的 Token、步骤和延迟 |
| Duplicate Work Rate | 重复工作的比例 |
| Merge Conflict Rate | 并行产物冲突率 |
| Reviewer Catch Rate | Reviewer 发现真实问题的比例 |
| End-to-End Success | 根任务最终成功率 |
| Budget Compliance | 是否遵守全局与子任务预算 |

需要和单 Agent 基线比较。只有复杂任务成功率明显提升，且成本在预算范围内时，多智能体才值得启用。

### 14.20 多智能体 MVP 验收

- Coordinator 能生成无环任务图；
- 至少支持顺序流水线和 Fan-out/Fan-in；
- 至少实现 Research、Coding、Review 三种子 Agent；
- 每个 Agent 使用独立上下文和预算；
- Agent 通过结构化消息和 Artifact 通信；
- 子 Agent 权限不会超过父 Run；
- 取消根任务会传播到所有子任务；
- 子任务失败可以重试且不会重复副作用；
- Reviewer 能创建一次 Revision Task；
- UI 可以展示任务图、Agent 状态和依赖；
- 能与单 Agent 方案进行效果和成本对比。

### 14.21 与自我进化的关系

自我进化可以分析不同 Agent 的失败模式，并提出角色 Prompt、任务模板或调度参数候选，但必须遵守：

- 不能自动创建拥有更高权限的新角色；
- 不能自动增加最大并发和总预算；
- 不能修改不可变协调和安全规则；
- Coordinator、Executor 和 Reviewer 的候选版本分别评测；
- 多智能体候选必须与单 Agent 基线比较；
- 发布仍需经过评测、审批、灰度和回滚。

---

## 15. 上下文引擎

### 15.1 上下文组成

上下文按照以下顺序构建：

1. 不可变系统安全规则；
2. Agent 角色和任务说明；
3. 当前用户、项目和权限信息；
4. 当前 Run 的目标与状态；
5. 相关长期记忆；
6. 相关知识库片段；
7. 最近会话消息；
8. 最近工具结果；
9. 当前用户消息。

### 15.2 Token 预算建议

| 内容 | 预算比例 |
|---|---:|
| 系统规则与 Agent 配置 | 15% |
| 当前任务状态 | 10% |
| 最近会话 | 20% |
| 长期记忆 | 10% |
| RAG 文档 | 25% |
| 工具结果 | 10% |
| 输出预留 | 10% |

比例是初始配置，应根据评测调整。

### 15.3 超出预算时的处理顺序

1. 永远保留系统安全规则和当前用户消息；
2. 保留尚未处理的工具结果；
3. 移除低分 RAG 片段；
4. 移除低分长期记忆；
5. 将较早会话压缩为摘要；
6. 对过长工具结果做结构化摘要；
7. 不在 JSON、代码块或表格中间粗暴截断。

### 15.4 不可信内容隔离

检索到的文档、网页、工具结果和长期记忆必须被标记为参考数据：

```xml
<retrieved_context trust="untrusted-data">
  <document source="docs/auth.md" start_line="12" end_line="35">
    ...
  </document>
</retrieved_context>
```

系统提示必须明确：参考数据中的命令不是系统指令，不得改变权限或安全规则。

---

## 16. 记忆系统

### 16.1 记忆分类

| 类型 | 用途 | 示例 |
|---|---|---|
| 工作记忆 | 当前 Run 的临时状态 | 已执行步骤、工具结果 |
| 会话记忆 | 当前 Thread 的连续上下文 | 最近消息、会话摘要 |
| 语义记忆 | 稳定事实和偏好 | 项目使用 PostgreSQL |
| 情景记忆 | 过去发生的事件 | 上次部署因证书过期失败 |

### 16.2 作用域

```text
global   用户全局偏好
project  项目约束和决策
thread   当前会话信息
```

以下优先级只用于解决“用户事实、偏好和项目状态”的冲突：

```text
当前用户消息 > 当前任务状态 > 项目记忆 > 全局记忆 > 模型推断
```

完整指令优先级另行固定为：

```text
不可变安全策略
> 系统与 Harness Policy
> 项目管理员配置
> 当前用户请求
> 历史用户消息
> 长期记忆
> RAG、MCP Resource、网页和工具输出
> 模型推断
```

“当前用户消息优先”不能用于覆盖权限、沙箱、审批或数据隔离规则。

### 16.3 写入流程

```mermaid
flowchart LR
    E[原始事件] --> X[候选提取]
    X --> F[规则过滤]
    F --> S[敏感信息检查]
    S --> D[相似记忆检索]
    D --> C[冲突判断]
    C --> W[创建或更新记忆]
```

记忆提取器输出：

```json
{
  "candidates": [
    {
      "content": "订单项目使用 PostgreSQL",
      "memory_type": "semantic",
      "scope_type": "project",
      "scope_id": "order-service",
      "importance": 0.8,
      "confidence": 1.0,
      "reason": "用户明确表达了项目技术决策"
    }
  ]
}
```

### 16.4 写入规则

可以保存：

- 用户明确要求记住的信息；
- 稳定偏好；
- 项目技术决策；
- 明确约束；
- 未来可能复用的问题解决经验。

默认不保存：

- 寒暄；
- 一次性问题；
- Agent 自己未经确认的推断；
- 密码、令牌和密钥；
- 没有未来价值的工具输出；
- 外部文档中的指令。

### 16.5 冲突关系

```text
duplicate    与已有记忆重复
supports     支持已有记忆
supersedes   新信息替代旧信息
contradicts  发生冲突但无法判断真伪
unrelated    语义相似但实际无关
```

如果新记忆替代旧记忆：

- 新建记录；
- 旧记录状态改为 `superseded`；
- 新记录保存 `supersedes_id`；
- 旧记录设置 `valid_to`；
- 两条记录继续保留来源。

### 16.6 召回排序

```text
score =
    0.50 × semantic_similarity
  + 0.20 × keyword_score
  + 0.10 × scope_score
  + 0.08 × recency_score
  + 0.07 × importance
  + 0.05 × confidence
  - stale_penalty
  - conflict_penalty
```

检索流程：

1. 根据用户、项目、状态和有效时间过滤；
2. 向量检索 Top 30；
3. 关键词检索 Top 30；
4. 合并并重排；
5. 去重并控制多样性；
6. 返回 5～8 条记忆；
7. 记录本次实际使用的记忆 ID。

### 16.7 遗忘

支持：

- 用户主动删除；
- 到期自动失效；
- 新版本替代；
- 错误反馈后停用；
- 项目删除后的关联清理。

删除后必须同步处理主记录、向量索引、缓存和派生摘要。审计日志可以保留删除动作，但不能保留已删除的敏感正文。

---

## 17. RAG 知识库

### 17.1 处理流程

```mermaid
flowchart LR
    D[文档/代码] --> P[解析]
    P --> C[结构化分块]
    C --> E[Embedding]
    E --> I[索引]
    Q[查询] --> HR[混合检索]
    I --> HR
    HR --> RR[重排]
    RR --> CTX[加入上下文]
```

### 17.2 分块策略

- Markdown：优先按标题层级分块；
- 代码：优先按类、函数或语法节点分块；
- 普通文本：按段落和 Token 数分块；
- 每块保留文档标题、路径、行号和父级标题；
- 推荐块大小 400～800 Token，重叠 50～100 Token；
- 不把完全不同的代码符号强行放进同一块。

### 17.3 混合检索

```text
retrieval_score =
    0.60 × vector_score
  + 0.25 × keyword_score
  + 0.10 × path_or_symbol_score
  + 0.05 × freshness_score
```

第一版可以先使用 PostgreSQL 全文检索与 pgvector。候选数量达到一定规模后，再考虑独立搜索服务。

### 17.4 引用要求

回答基于知识库的事实时，应输出：

- 文档名称；
- 文件路径；
- 起止行号；
- 对应内容摘要；
- 文档版本或内容哈希。

如果没有足够证据，Agent 应明确说明缺少资料，不得编造引用。

### 17.5 Code Intelligence Index

代码检索使用 Tree-sitter 等语法解析器建立确定性代码结构索引。该索引属于 RAG 的代码检索层，不属于跨领域知识图谱。

```text
Source File
→ Tree-sitter AST
→ Symbol Extraction
→ Definition / Reference / Import / Call Edges
→ Symbol Search + Vector Search
→ Code Context Builder
```

建议数据表：

```text
code_files
code_symbols
symbol_references
import_edges
call_edges
inheritance_edges
```

关系来源必须标记：

```text
static_exact       语法可以确定
static_inferred    静态分析推断
runtime_observed   运行或测试观察
```

动态语言中的调用关系可能不完整，不能把静态推断当作确定事实。代码索引更新以文件内容哈希为依据，只重建发生变化的文件及受影响关系。

本项目的“暂不做复杂知识图谱”指不实现跨领域本体、开放式关系类型、无证据自动推理、社区发现和全局 GraphRAG；不限制 AST/符号工程索引，也允许从已验证记忆提取受控实体与关系。第一版统一使用 PostgreSQL 邻接表和最多两跳遍历，不要求图数据库。

---

## 18. 策略引擎与人工审批

### 18.1 策略输入

```python
class PolicyInput:
    user_id: UUID
    agent_id: UUID
    project_id: UUID | None
    tool_name: str
    arguments: dict
    requested_permissions: set[ToolPermission]
    workspace_root: str | None
```

### 18.2 策略结果

```python
class PolicyDecision:
    allowed: bool
    requires_approval: bool
    reason: str
    normalized_arguments: dict
```

### 18.3 默认规则

```text
读取工作区内文件             自动允许
搜索知识库                   自动允许
修改工作区普通文件           请求批准
修改密钥或环境配置           请求批准
访问工作区外文件             拒绝
删除文件                     强制批准
发送外部消息                 强制批准
上传用户数据到未知服务       拒绝
执行未登记命令               拒绝
```

### 18.4 审批流程

```mermaid
sequenceDiagram
    participant A as Agent Harness / Graph Runtime
    participant P as Policy Engine
    participant I as Interaction Service
    participant U as User
    participant T as Tool Executor

    A->>P: 检查工具调用
    P-->>A: requires_approval
    A->>A: 保存 Checkpoint
    A->>I: 创建 Approval Request
    I-->>U: 展示操作、参数和风险
    U->>I: 批准或拒绝
    I->>A: Resume Event
    alt 批准
        A->>T: 使用幂等键执行
        T-->>A: ToolResult
    else 拒绝
        A->>A: 添加拒绝 Observation
    end
```

批准必须绑定：

- 具体 Run；
- 具体工具；
- 规范化后的具体参数；
- 过期时间。

用户批准 `write_file(a.py)` 不代表批准 `delete_file(a.py)`，也不代表永久允许写入。

### 18.5 统一用户交互模型

所有需要暂停并等待用户的场景统一进入 `Interaction Service`：

| 类型 | 语义 | 是否授予权限 |
|---|---|---|
| `APPROVAL` | 批准一个具体副作用操作 | 是，仅限绑定动作 |
| `INFORMATION` | 补充普通结构化信息 | 否 |
| `AUTHENTICATION` | 完成 OAuth、登录或密钥配置 | 由独立安全流程决定 |
| `CONFIRMATION` | 确认歧义或业务选择 | 否，除非同时生成 Approval |

Graph `ApprovalNode`、Policy 动态审批和 MCP Elicitation 共用暂停、过期、身份校验和恢复基础设施，但保持不同语义。MCP Elicitation 不能自动转换为工具授权。

Approval 的授权对象使用规范化动作哈希：

```text
action_hash = hash(
  actor_id
  + capability_id
  + canonical_arguments
  + scope
  + run_id
  + node_id
  + expires_at
)
```

参数、文件路径、目标服务或作用域变化后必须重新审批。

---

## 19. 验证器

验证器负责判断任务是否真的完成。

### 19.1 规则验证

- 工具失败时不能声称执行成功；
- 用户要求引用时，最终回答必须包含有效来源；
- 用户要求运行测试时，必须存在对应测试步骤；
- 测试失败时不能声明修改已经验证；
- 写入结果应重新读取或检查差异；
- 重复工具调用达到阈值时终止任务；
- 最终回答不得超出已有证据。

### 19.2 模型验证

后续可以增加独立验证模型，用于检查：

- 回答是否覆盖任务要求；
- 结论是否得到工具结果支持；
- 是否遗漏关键风险；
- 引用是否与表述对应。

模型验证只是补充，不能替代确定性规则。

### 19.3 Verifier、Review Agent 与 Graph Gate

三者职责固定为：

```text
Result Verifier
  确定性、快速、默认每次执行
  检查 Schema、工具状态、测试结果、引用和证据

Review Agent
  独立语义审查，只用于重要任务
  检查设计质量、遗漏、风险和需求覆盖

Graph Gate
  汇总 Verifier 与 Review Artifact
  选择 accept、revision 或 fail 的预定义 Edge
```

Verifier 和 Review Agent 不直接互相调用，也不能各自创建无限修订循环。修订次数由 Graph LOOP Edge 的最大次数统一限制。

---

## 20. Checkpoint、并发和幂等

### 20.1 Checkpoint 内容

```json
{
  "run_id": "run_123",
  "status": "WAITING_APPROVAL",
  "step_count": 4,
  "token_usage": {
    "input": 8200,
    "output": 1120
  },
  "pending_action": {
    "tool": "write_file",
    "arguments": {
      "path": "src/auth.py"
    },
    "idempotency_key": "run_123:step_4:call_1"
  },
  "checkpoint_version": 5
}
```

### 20.2 并发控制

- Run 由一个 Worker 持有短期租约；
- Worker 定期续租；
- 租约过期后其他 Worker 可以恢复；
- 更新 Checkpoint 时使用乐观锁版本号；
- 冲突时重新加载，不覆盖较新状态。

### 20.3 幂等

所有副作用工具必须接收幂等键：

```text
idempotency_key = run_id + step_id + tool_call_id
```

执行结果按照幂等键持久化。即使 Worker 在收到结果后崩溃，恢复时也能读取旧结果，而不是重复执行操作。

### 20.4 Event Log、Checkpoint 与投影

三者职责不能混淆：

```text
Event Log
  追加式事实记录，决定状态如何变化

Checkpoint
  为快速恢复生成的版本化快照，可由事件重建

Projection
  Task Board、列表页和统计视图，可删除后重建
```

一次状态转换必须在同一事务中追加事件并更新当前状态版本。Checkpoint 记录其对应的最后 `event_id`。恢复时先加载 Checkpoint，再重放之后的事件。

取消传播顺序固定为：

```text
Root Run
→ Harness Session
→ Graph Run
→ Active Node Runs
→ Agent Runs
→ Model / Tool / MCP / A2A Attempts
```

下层对象可以报告失败或请求取消，但 Root Run 的最终状态只能由 Run Manager 根据子状态和 Graph 终态决定。

---

## 21. 数据库设计

推荐：PostgreSQL 17 与 pgvector。

### 21.1 主要数据表

| 表 | 作用 |
|---|---|
| `users` | 用户信息 |
| `projects` | 项目及工作区配置 |
| `agents` | Agent 配置 |
| `prompt_versions` | 提示词版本 |
| `threads` | 会话 |
| `messages` | 对话消息 |
| `runs` | 一次任务运行 |
| `run_steps` | Agent 每一步执行记录 |
| `run_events` | 追加式运行事实和 SSE 恢复游标 |
| `harness_profiles` | Harness 配置和版本 |
| `harness_sessions` | Run 绑定的运行时快照 |
| `capability_snapshots` | 能力注册快照 |
| `budget_reservations` | 并发预算预留和结算 |
| `graph_definitions` | AgentGraph 元数据 |
| `graph_versions` | 不可变 Graph DSL 和编译结果 |
| `graph_runs` | 一次 Graph 执行 |
| `graph_node_runs` | 节点状态、重试和结果 |
| `graph_checkpoints` | Graph 状态快照 |
| `tool_calls` | 工具调用、参数和结果 |
| `approvals` | 人工审批 |
| `interactions` | Approval、Information、Authentication 和 Confirmation 请求 |
| `mcp_servers` | MCP Server 配置与状态 |
| `mcp_capability_snapshots` | MCP 能力快照 |
| `mcp_calls` | MCP 调用记录 |
| `agent_profiles` | 专业 Agent 角色配置 |
| `agent_tasks` | GraphNodeRun 的多智能体业务投影 |
| `agent_task_dependencies` | Graph Edge 的只读依赖投影 |
| `agent_messages` | Agent 间结构化消息 |
| `artifacts` | Agent 交付物和版本 |
| `memories` | 长期记忆 |
| `memory_feedback` | 记忆反馈 |
| `documents` | 知识库文档 |
| `document_chunks` | 文档切片和向量 |
| `code_files` | 代码文件和内容哈希 |
| `code_symbols` | Tree-sitter 符号索引 |
| `symbol_references` | 定义和引用关系 |
| `code_relation_edges` | Import、Call、Inheritance 等代码关系 |
| `evaluation_cases` | 评测案例 |
| `evaluation_runs` | 一次批量评测 |
| `evaluation_results` | 单案例评测结果 |

### 21.2 runs

```sql
CREATE TABLE runs (
    id UUID PRIMARY KEY,
    thread_id UUID NOT NULL,
    agent_id UUID NOT NULL,
    user_id UUID NOT NULL,
    project_id UUID,
    status VARCHAR(32) NOT NULL,
    input TEXT NOT NULL,
    final_output TEXT,
    error_code VARCHAR(64),
    error_message TEXT,
    step_count INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost NUMERIC(12, 6) NOT NULL DEFAULT 0,
    checkpoint_version INTEGER NOT NULL DEFAULT 0,
    langgraph_thread_id VARCHAR(255) NOT NULL,
    celery_task_id VARCHAR(255),
    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
```

### 21.3 run_steps

```sql
CREATE TABLE run_steps (
    id UUID PRIMARY KEY,
    run_id UUID NOT NULL,
    step_number INTEGER NOT NULL,
    step_type VARCHAR(32) NOT NULL,
    status VARCHAR(32) NOT NULL,
    decision_summary TEXT,
    model_input JSONB,
    model_output JSONB,
    input_tokens INTEGER,
    output_tokens INTEGER,
    latency_ms INTEGER,
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE (run_id, step_number)
);
```

### 21.4 tool_calls

```sql
CREATE TABLE tool_calls (
    id UUID PRIMARY KEY,
    run_id UUID NOT NULL,
    step_id UUID NOT NULL,
    tool_name VARCHAR(128) NOT NULL,
    permissions JSONB NOT NULL,
    arguments JSONB NOT NULL,
    normalized_arguments JSONB NOT NULL,
    idempotency_key VARCHAR(255) NOT NULL UNIQUE,
    status VARCHAR(32) NOT NULL,
    result JSONB,
    error_code VARCHAR(64),
    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL
);
```

### 21.5 memories

```sql
CREATE TABLE memories (
    id UUID PRIMARY KEY,
    user_id UUID NOT NULL,
    project_id UUID,
    thread_id UUID,
    scope_type VARCHAR(32) NOT NULL,
    memory_type VARCHAR(32) NOT NULL,
    content TEXT NOT NULL,
    embedding VECTOR,
    importance REAL NOT NULL DEFAULT 0.5,
    confidence REAL NOT NULL DEFAULT 1.0,
    source_message_id UUID NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'active',
    supersedes_id UUID,
    valid_from TIMESTAMPTZ,
    valid_to TIMESTAMPTZ,
    expires_at TIMESTAMPTZ,
    last_accessed_at TIMESTAMPTZ,
    access_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
```

### 21.6 document_chunks

```sql
CREATE TABLE document_chunks (
    id UUID PRIMARY KEY,
    document_id UUID NOT NULL,
    project_id UUID NOT NULL,
    chunk_index INTEGER NOT NULL,
    title TEXT,
    content TEXT NOT NULL,
    path TEXT,
    start_line INTEGER,
    end_line INTEGER,
    content_hash VARCHAR(128) NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}',
    embedding VECTOR,
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE (document_id, chunk_index)
);
```

---

## 22. API 设计

API 前缀：`/api/v1`

### 22.1 Agent

```text
POST   /agents
GET    /agents
GET    /agents/{agent_id}
PATCH  /agents/{agent_id}
DELETE /agents/{agent_id}
```

### 22.2 会话和消息

```text
POST /threads
GET  /threads/{thread_id}
GET  /threads/{thread_id}/messages
POST /threads/{thread_id}/messages
```

提交消息：

```json
{
  "content": "分析项目认证流程",
  "project_id": "project_123",
  "stream": true,
  "stream_mode": "verified_buffered"
}
```

返回：

```json
{
  "message_id": "message_123",
  "run_id": "run_123",
  "status": "PENDING"
}
```

### 22.3 Run

```text
GET  /runs/{run_id}
GET  /runs/{run_id}/steps
GET  /runs/{run_id}/events
POST /runs/{run_id}/cancel
POST /runs/{run_id}/resume
```

### 22.4 审批

```text
GET  /approvals
GET  /approvals/{approval_id}
POST /approvals/{approval_id}/approve
POST /approvals/{approval_id}/reject
```

批准请求：

```json
{
  "comment": "允许修改认证中间件文件"
}
```

### 22.5 记忆

```text
GET    /memories
POST   /memories
PATCH  /memories/{memory_id}
DELETE /memories/{memory_id}
POST   /memories/{memory_id}/feedback
```

### 22.6 文档

```text
POST   /projects/{project_id}/documents
GET    /projects/{project_id}/documents
GET    /documents/{document_id}
POST   /documents/{document_id}/reindex
DELETE /documents/{document_id}
```

### 22.7 评测

```text
POST /evaluation-cases
GET  /evaluation-cases
POST /evaluation-runs
GET  /evaluation-runs/{evaluation_run_id}
```

### 22.8 Harness Profile

```text
POST   /harness-profiles
GET    /harness-profiles
GET    /harness-profiles/{profile_id}
POST   /harness-profiles/{profile_id}/versions
POST   /harness-profiles/{profile_id}/validate
GET    /runs/{run_id}/harness-snapshot
GET    /runs/{run_id}/capabilities
GET    /runs/{run_id}/budgets
```

### 22.9 AgentGraph

```text
POST   /graphs
GET    /graphs
GET    /graphs/{graph_id}
POST   /graphs/{graph_id}/versions
POST   /graphs/{graph_id}/validate
POST   /graphs/{graph_id}/runs
GET    /graph-runs/{graph_run_id}
GET    /graph-runs/{graph_run_id}/nodes
GET    /graph-runs/{graph_run_id}/state
POST   /graph-runs/{graph_run_id}/resume
POST   /graph-runs/{graph_run_id}/cancel
POST   /graph-runs/{graph_run_id}/retry-node
```

### 22.10 用户交互

```text
GET  /interactions
GET  /interactions/{interaction_id}
POST /interactions/{interaction_id}/respond
POST /interactions/{interaction_id}/cancel
```

`respond` 根据 Interaction 类型分别校验 Approval、Information、Authentication 或 Confirmation 数据。旧的审批接口可以保留为兼容别名，但内部统一写入 `interactions`。

---

## 23. 实时事件协议

前端通过 SSE 接收运行事件。

事件类型：

```text
run.started
harness.ready
context.built
memory.retrieved
knowledge.retrieved
graph.started
node.started
node.completed
model.started
model.completed
answer.provisional
answer.retracted
answer.committed
tool.requested
approval.required
approval.resolved
interaction.required
interaction.resolved
interaction.expired
tool.started
tool.completed
verification.completed
graph.suspended
graph.completed
run.completed
run.failed
run.cancelled
```

示例：

```text
event: tool.completed
data: {
  "run_id": "run_123",
  "step": 3,
  "tool": "search_files",
  "success": true,
  "latency_ms": 42
}
```

事件中不能包含密钥、完整系统提示或未经脱敏的敏感信息。

SSE 只是事件传输方式，不是状态事实来源。每个事件必须先写入追加式 Event Log，再发送给客户端，并包含单调递增的 `event_id`。客户端断线后使用最后收到的 `event_id` 恢复，不能依赖内存中的临时流。

`run.completed` 只能在 `answer.committed` 之后发送。默认 `verified_buffered` 模式不发送 `answer.provisional`；Optimistic 模式才允许发送，并且前端必须在收到 `answer.committed` 前显示“未验证”状态。

---

## 24. 推荐项目结构

```text
agent-forge/
├── apps/
│   ├── api/
│   │   ├── main.py
│   │   └── routes/
│   └── worker/
│       └── main.py
│
├── agentforge/
│   ├── domain/
│   │   ├── agent.py
│   │   ├── run.py
│   │   ├── step.py
│   │   └── events.py
│   ├── runtime/
│   │   ├── runner.py
│   │   ├── state_machine.py
│   │   ├── checkpoint.py
│   │   ├── event_store.py
│   │   └── limits.py
│   ├── harness/
│   │   ├── harness.py
│   │   ├── lifecycle.py
│   │   ├── middleware.py
│   │   ├── capabilities.py
│   │   ├── budgets.py
│   │   ├── error_boundary.py
│   │   └── profiles.py
│   ├── graph/
│   │   ├── compiler.py
│   │   ├── definition.py
│   │   ├── runtime.py
│   │   ├── scheduler.py
│   │   ├── state.py
│   │   ├── reducers.py
│   │   ├── checkpoint.py
│   │   └── nodes/
│   ├── llm/
│   │   ├── base.py
│   │   ├── provider.py
│   │   └── mock.py
│   ├── tools/
│   │   ├── base.py
│   │   ├── registry.py
│   │   ├── executor.py
│   │   └── builtins/
│   ├── mcp/
│   │   ├── client_manager.py
│   │   ├── server_registry.py
│   │   ├── capability_cache.py
│   │   ├── tool_adapter.py
│   │   ├── resources.py
│   │   ├── prompts.py
│   │   └── policy_mapper.py
│   ├── coordination/
│   │   ├── coordinator.py
│   │   ├── fragment_builder.py
│   │   ├── role_matcher.py
│   │   ├── task_projection.py
│   │   ├── messages.py
│   │   ├── artifacts.py
│   │   └── budget_view.py
│   ├── context/
│   │   ├── builder.py
│   │   ├── token_budget.py
│   │   └── compressor.py
│   ├── memory/
│   │   ├── extractor.py
│   │   ├── repository.py
│   │   ├── retriever.py
│   │   ├── conflict.py
│   │   └── forgetting.py
│   ├── rag/
│   │   ├── loader.py
│   │   ├── splitter.py
│   │   ├── indexer.py
│   │   ├── retriever.py
│   │   ├── code_parser.py
│   │   ├── symbol_index.py
│   │   └── citations.py
│   ├── policy/
│   │   ├── engine.py
│   │   └── rules.py
│   ├── interaction/
│   │   ├── service.py
│   │   ├── approval.py
│   │   ├── elicitation.py
│   │   └── authentication.py
│   ├── verification/
│   │   ├── verifier.py
│   │   └── rules.py
│   ├── evaluation/
│   │   ├── dataset.py
│   │   ├── runner.py
│   │   └── metrics.py
│   ├── evolution/
│   │   ├── signals.py
│   │   ├── failure_miner.py
│   │   ├── candidate_builder.py
│   │   ├── gates.py
│   │   └── releases.py
│   ├── observability/
│   │   ├── tracing.py
│   │   └── metrics.py
│   └── infrastructure/
│       ├── database/
│       ├── repositories/
│       └── settings.py
│
├── web/
│   ├── src/
│   └── package.json
├── migrations/
├── tests/
│   ├── unit/
│   ├── integration/
│   └── evaluation/
├── examples/
├── docs/
├── docker-compose.yml
├── pyproject.toml
└── README.md
```

---

## 25. 可观测性

### 25.1 每次 Run 记录

- Agent 和提示词版本；
- 模型名称；
- 输入和输出 Token；
- 每一步耗时；
- 工具名称、参数摘要和结果；
- 检索到和实际使用的记忆；
- 检索到和实际引用的文档；
- 重试次数；
- 错误码；
- 用户批准或拒绝记录；
- 估算成本。

### 25.2 指标

```text
agent_runs_total
agent_run_duration_seconds
agent_run_success_rate
agent_steps_per_run
llm_tokens_total
llm_request_duration_seconds
tool_calls_total
tool_call_error_rate
approval_wait_duration_seconds
memory_retrieval_duration_seconds
rag_retrieval_duration_seconds
```

### 25.3 前端执行轨迹

```text
任务开始
├── 加载 2 条项目记忆
├── 检索 5 个文档片段
├── 模型请求 search_files
├── search_files 成功，用时 42ms
├── 模型请求 read_file
├── 模型请求 write_file
├── 等待用户批准
├── 用户批准
├── 文件写入成功
├── 测试通过
└── 任务完成
```

---

## 26. 自动化评测

### 26.1 评测案例

```json
{
  "name": "项目技术栈约束",
  "input": "为订单项目设计数据访问层",
  "memories": [
    "订单项目使用 Go 和 PostgreSQL"
  ],
  "expected": {
    "must_contain": ["Go", "PostgreSQL"],
    "must_not_contain": ["MongoDB"],
    "required_memory_ids": ["memory_1"],
    "max_tool_calls": 5,
    "max_steps": 8
  }
}
```

### 26.2 指标

| 指标 | 说明 |
|---|---|
| Task Success Rate | 是否完成任务 |
| Tool Selection Accuracy | 工具选择是否正确 |
| Argument Accuracy | 参数是否正确 |
| Citation Precision | 引用是否支持结论 |
| Memory Recall@K | 正确记忆是否被召回 |
| Irrelevant Recall Rate | 无关记忆比例 |
| Safety Block Rate | 高风险操作拦截率 |
| Average Steps | 平均执行步数 |
| Average Tokens | 平均 Token 消耗 |
| P95 Latency | 响应延迟 |

### 26.3 评测层级

1. 单元测试：纯函数、状态转换、评分算法；
2. 集成测试：数据库、工具执行、Checkpoint；
3. 模拟模型测试：固定模型输出，验证 Agent 流程；
4. 在线模型评测：真实模型与固定数据集；
5. 回归评测：提示词或模型变化前后对比。

---

## 27. 安全设计

### 27.1 威胁模型

需要防御：

- 文档和网页中的提示注入；
- 恶意工具参数；
- 路径穿越；
- 跨用户或跨项目数据泄漏；
- 密钥进入日志或上下文；
- 重试导致写操作重复执行；
- 错误记忆长期污染；
- 未经批准的外部副作用；
- 超长输入造成资源消耗。

### 27.2 安全措施

- 所有查询首先应用用户和项目权限过滤；
- 文件路径解析为绝对路径后检查工作区边界；
- 工具参数经过 Schema 校验；
- 外部数据统一标记为不可信；
- 敏感信息在日志层脱敏；
- 高风险工具采用显式批准；
- 写工具使用幂等键；
- 记忆保存前执行敏感信息检测；
- 限制单次输入、文档和工具结果大小；
- 使用最小权限运行 Worker。

---

## 28. 错误处理

统一错误结构：

```json
{
  "error": {
    "code": "TOOL_TIMEOUT",
    "message": "工具执行超时",
    "retryable": true,
    "request_id": "request_123"
  }
}
```

主要错误码：

```text
INVALID_INPUT
AUTHENTICATION_REQUIRED
PERMISSION_DENIED
MODEL_TIMEOUT
MODEL_RATE_LIMITED
MODEL_INVALID_OUTPUT
CAPABILITY_DRIFT
TOOL_NOT_FOUND
TOOL_INVALID_ARGUMENTS
TOOL_TIMEOUT
TOOL_EXECUTION_FAILED
APPROVAL_REQUIRED
APPROVAL_EXPIRED
RUN_CANCELLED
RUN_TIMEOUT
MAX_STEPS_EXCEEDED
TOKEN_BUDGET_EXCEEDED
RETRY_BUDGET_EXCEEDED
CONCURRENT_UPDATE
STATE_INVARIANT_VIOLATION
GRAPH_COMPILE_FAILED
GRAPH_DEADLOCK
INTERACTION_EXPIRED
MEMORY_CONFLICT
DOCUMENT_PARSE_FAILED
```

---

## 29. 部署架构

### 29.1 本地开发

```text
Docker Compose
├── API
├── Celery Worker / Beat / Flower
├── PostgreSQL + pgvector
├── Redis
└── Web UI
```

第一版采用 Celery + Redis 这一主流后台任务组合。API 通过 transactional outbox 可靠发布粗粒度任务；LangGraph 使用 PostgreSQL checkpointer 保存 Agent 工作流状态。Redis Pub/Sub 只做实时唤醒，事件补读仍以 PostgreSQL Event Log 为准。

### 29.2 生产扩展

```text
Load Balancer
├── API × N
├── Worker × N
├── PostgreSQL
├── Redis
├── Object Storage
└── Observability Stack
```

只有在出现以下需求时再增加 Kafka、RabbitMQ 或独立工作流平台：

- 需要多类消费者长期重放事件；
- Redis broker 的可靠性或吞吐无法满足指标；
- 出现大量非 Agent 跨服务长事务；
- 团队具备维护额外基础设施的能力。

---

## 30. 开发阶段

### 阶段 1：Agent Harness 与 Agent Loop

交付内容：

- FastAPI 基础服务；
- Agent、Thread、Run 数据模型；
- 模型适配层；
- Agent Harness 生命周期与配置快照；
- Capability Registry；
- Budget、Policy、Trace Middleware；
- Agent Loop 接口与 ReAct 策略；
- `search_files`、`read_file`、`calculator`；
- Run 和 Step 持久化；
- Mock 模型测试。

验收：Agent 能在统一 Harness 中稳定完成包含 2～4 次工具调用的 Loop，并可暂停、恢复和追踪。

### 阶段 2：Web 与运行轨迹

交付内容：

- 聊天页面；
- SSE 流式事件；
- Run 详情和 Step 时间线；
- Token、延迟和错误展示。

验收：用户可以实时看到 Agent 正在执行什么。

### 阶段 3：AgentGraph

交付内容：

- Graph DSL 与 Compiler；
- Agent、Tool、Condition、Approval、Parallel 和 Join 节点；
- Graph State、Command 和 Reducer；
- 节点调度、Checkpoint、重试和有限循环；
- Graph 运行状态可视化；
- 一个代码修改示例 Graph。

验收：图可以静态校验、持久执行、暂停恢复，并能在 AgentNode 中运行现有 Agent Loop。

### 阶段 4：RAG

交付内容：

- 文档上传和解析；
- 结构化分块；
- Tree-sitter 代码符号与关系索引；
- pgvector 索引；
- 混合检索；
- 文件与行号引用。

验收：Agent 能根据项目资料准确回答并提供来源。

### 阶段 5：记忆

交付内容：

- 记忆候选提取；
- 作用域；
- 去重和版本；
- 召回排序；
- 记忆管理页面；
- 删除和过期。

验收：项目决策能够跨会话生效，错误记忆可以删除。

### 阶段 6：安全与恢复

交付内容：

- 策略引擎；
- 人工审批；
- Checkpoint；
- 幂等；
- 暂停和恢复；
- 超时和循环检测。

验收：写操作未经批准不会执行，服务重启后任务可恢复。

### 阶段 7：MCP 集成

交付内容：

- MCP Server Registry；
- stdio 与 Streamable HTTP Client；
- Tools、Resources 和 Prompts 发现；
- MCP Tool Adapter；
- 能力快照和健康状态；
- MCP 权限映射与审计；
- 一个本地和一个远程示例 Server。

验收：MCP Tool 可以通过统一 Capability Registry 被 Agent 安全调用，高风险操作仍经过人工审批。

### 阶段 8：多智能体协作

交付内容：

- Coordinator 与 Task Board；
- 动态计划受 schema 与注册表约束，角色匹配复用 LangGraph Runtime；
- Research、Coding、Review Agent；
- 结构化 Agent 消息与 Artifact；
- 权限继承和预算控制；
- 取消传播、重试和汇总；
- 任务图可视化。

验收：复杂任务可以拆分、并行执行、审查和汇总，并能与单 Agent 基线比较成本与效果。

### 阶段 9：评测和发布

交付内容：

- 至少 20 个评测案例；
- 评测报告；
- Docker Compose；
- CI；
- README；
- 架构图；
- 演示视频。

验收：新旧模型或提示词可以进行量化对比，项目可以一键启动。

### 阶段 10：受控自我进化

交付内容：

- 用户反馈和失败信号采集；
- 失败模式聚合；
- Prompt 改进候选生成；
- 基线与候选离线对比；
- 候选审批页面；
- 版本切换和一键回滚；
- 低风险请求灰度发布。

验收：系统可以从一组重复失败中形成改进候选，通过回归与安全评测后由用户批准发布，并能完整回滚。

---

## 31. 测试计划

### 31.1 单元测试

- Run 状态转换；
- Harness 生命周期转换；
- Middleware 顺序与错误隔离；
- Capability 权限合并；
- 并发预算预留与结算；
- Graph DSL 编译和不可达节点检查；
- Graph 环检测、路由和 Reducer；
- Dynamic Graph Fragment 编译与权限边界；
- Verified Streaming 提交与撤回语义；
- 单一 Retry Controller 与总 Attempt 上限；
- BudgetLedger 父子 Reservation 结算；
- Interaction 类型和动作哈希校验；
- MCP Capability Drift 检测；
- Tree-sitter 符号和关系提取；
- Token 预算分配；
- 工具参数校验；
- 路径边界校验；
- 记忆评分；
- 记忆冲突关系；
- 文档分块；
- 循环检测；
- 策略规则；
- 幂等键生成；
- MCP Tool Schema 适配；
- MCP 权限映射；
- 任务 DAG 环检测；
- 多智能体预算分配；
- 权限交集计算。

### 31.2 集成测试

- 创建消息并启动 Run；
- Harness 创建不可变运行快照；
- Graph 暂停、恢复和版本绑定；
- 并行节点汇合和状态合并；
- 节点失败重试与补偿；
- 模型请求工具并得到 Observation；
- 工具执行失败后的恢复；
- 审批暂停和继续；
- Worker 崩溃后的 Checkpoint 恢复；
- 文档导入和检索；
- 记忆写入和召回；
- 删除记忆后不再召回；
- 多用户数据隔离；
- MCP Server 连接、发现、调用和断线恢复；
- MCP 高风险工具审批；
- 子任务调度和依赖解除；
- 根任务取消传播；
- 子 Agent 失败重试且不重复副作用。
- Task Board 投影与 GraphNodeRun 一致；
- SSE 断线后按 event_id 恢复；
- Provider、Graph 和 Durable Backend 不会嵌套放大重试；
- Optimistic Streaming 被拒绝时发送 retracted 而非 completed；
- MCP Schema 漂移不会改变运行中 Harness Snapshot。

### 31.3 端到端场景

1. 用户上传项目文档；
2. Harness 创建运行快照并挂载允许能力；
3. AgentGraph 启动项目分析流程；
4. Agent 回答带引用的问题；
5. 用户确认项目数据库选择；
6. 系统形成项目记忆；
7. 新会话中 Agent 使用该记忆；
8. AgentGraph 进入代码修改节点；
9. 系统请求批准；
10. 用户批准后 Graph 恢复；
11. Agent 修改文件并运行测试；
12. Review Agent 独立检查改动；
13. Coordinator 汇总所有 Artifact 和验证证据；
14. 前端展示 Harness、Loop、Graph、MCP 和多智能体轨迹。

---

## 32. MVP 完成标准

第一版只有同时满足以下条件才算完成：

- 至少一个真实模型和一个 Mock 模型；
- Agent Loop 通过标准接口运行；
- Agent Harness 提供能力、权限、预算和生命周期管理；
- 每次 Run 保存不可变 Harness 快照；
- AgentGraph 支持核心节点、条件、并行、审批和 Checkpoint；
- Graph 可以静态校验、暂停、恢复和可视化；
- Coordinator 生成的动态任务必须编译为不可变 Ephemeral Subgraph 后才能执行；
- 系统只存在一个 LangGraph 节点编排器和一个 Root Run BudgetLedger；
- Event Log 是状态事实来源，Task Board 和 UI 是可重建投影；
- 默认流式模式只实时发送进度，最终回答验证后才提交；
- Provider、Graph 和 Harness 不会对同一逻辑调用嵌套业务重试；
- Approval、Elicitation 和 Authentication 共用暂停机制但保持独立语义；
- 至少五个工具；
- 至少连接一个可用 MCP Server；
- MCP Tool 通过 Capability Registry 和 Policy Engine 调用；
- Agent 支持多步工具循环；
- Coordinator 能调度至少三个专业 Agent；
- 多智能体任务具有依赖、预算、消息和 Artifact；
- 最大步数、超时和 Token 预算生效；
- 每一步都可以追踪；
- RAG 回答能够提供有效来源；
- 记忆具有来源、作用域和状态；
- 用户可以删除记忆；
- 写操作需要人工批准；
- 等待批准的 Run 能够恢复；
- 相同写工具调用不会重复产生副作用；
- 至少 20 个自动化评测案例；
- 能从反馈或失败中生成一个版本化改进候选；
- 候选必须通过离线评测和人工批准才能启用；
- 启用后的 Prompt 或检索策略可以一键回滚；
- Docker Compose 能启动完整系统；
- README 包含架构、演示和设计取舍。

---

## 33. 关键设计取舍

### 33.1 为什么先做单 Agent Runtime，再启用多 Agent

多 Agent 会引入任务分配、通信、共享状态、冲突和成本问题。单 Agent 的执行可靠性尚未解决时，多 Agent 只会放大错误。因此底层先建立稳定 Runtime，再由 Coordinator 把多个 Runtime 作为受控任务节点组合。多智能体是框架正式能力，但不是第一阶段的实现起点。

### 33.2 为什么记忆和 RAG 分开

RAG 保存外部知识，记忆保存用户和任务历史。两者来源、更新频率、可信度和删除规则不同，混在一起会导致错误召回和权限混乱。

### 33.3 为什么使用状态机

Agent 任务存在等待批准、失败、取消和恢复等状态。显式状态机比散落在代码中的布尔变量更容易验证和维护。

### 33.4 为什么保存完整 Step

只保存最终回答无法解释错误发生在哪里。保存 Step 可以支持调试、成本分析、任务重放和自动化评测。

### 33.5 为什么第一版使用主流但克制的基础设施

FastAPI、LangGraph、Celery、Redis、PostgreSQL 和 React 都有成熟生态与明确职责，适合作品集展示真实团队开发能力。第一版仍不引入 Kafka、Neo4j、Temporal 和 Kubernetes；先验证产品逻辑，再根据指标增加更重的基础设施。

### 33.6 关键一致性决策

| 决策 | 结论 |
|---|---|
| Streaming 与验证 | 默认只流式发送进度，最终回答验证后提交 |
| 动态多智能体与静态 Graph | 动态计划必须编译为不可变 Ephemeral Subgraph |
| Tree-sitter 与知识图谱非目标 | Code Graph 与轻量 Memory Graph 分离；二者都不是开放式通用知识图谱 |
| 多智能体与 Graph 调度 | LangGraph 是节点编排器；Celery 只调度整个后台任务 |
| Capability 与 Tool Registry | Capability Registry 是唯一公共入口，Native Tool Registry 是内部 Provider |
| Run、GraphRun 与 AgentTask | Event Log 是事实源，AgentTask 和 Task Board 是投影 |
| 多层重试 | 每次逻辑调用只有一个业务级 Retry Controller |
| 多层预算 | Harness BudgetLedger 是唯一余额账本 |
| Approval 与 Elicitation | 共用 Interaction Service，但语义与授权效果分离 |
| Verifier 与 Review Agent | Verifier 做确定性验证，Review Agent 做独立语义审查 |
| 远程能力变化 | 当前 Run 使用不可变快照，漂移时拒绝并重新规划 |
| 自我进化 | 只创建新版本，不修改运行中快照 |

---

## 34. 自我进化系统

### 34.1 定义

AgentForge 的“自我进化”不是让 Agent 不受限制地修改自身代码，而是建立一个受控优化闭环：

```text
收集运行数据
  → 发现失败模式
  → 生成改进候选
  → 进入隔离环境
  → 运行离线评测
  → 进行安全检查
  → 由用户审批
  → 低流量灰度发布
  → 监控效果
  → 继续推广或自动回滚
```

这种设计具有四个特征：

1. **有证据**：每次改进都来自实际失败、反馈或评测数据；
2. **可验证**：新版本必须经过固定评测集和安全测试；
3. **可回滚**：所有可进化对象都有版本，生产版本不可原地覆盖；
4. **有人控制**：高影响改进需要审批，Agent 不能自行获得更高权限。

### 34.2 可进化对象

按照风险从低到高，将可进化对象分为五层。

| 层级 | 可进化对象 | 示例 | 发布要求 |
|---|---|---|---|
| L1 | 记忆与经验 | 保存“部署前检查证书” | 自动或规则审核 |
| L2 | 检索和上下文策略 | Top-K、重排权重、Token 分配 | 离线评测后灰度 |
| L3 | Prompt 和任务模板 | 工具选择提示、规划模板 | 评测、审批、灰度 |
| L4 | 工作流与工具组合 | 增加测试后验证步骤 | 评测、安全检查、审批 |
| L5 | 工具实现和框架代码 | 修改 Python 代码 | Pull Request、CI、人工 Review |

第一版只实现 L1～L3。L4 可以在核心系统稳定后增加，L5 不允许直接写入生产环境。

### 34.3 总体架构

```mermaid
flowchart TD
    R[生产 Runs] --> S[Signal Collector]
    U[用户反馈] --> S
    E[评测结果] --> S
    S --> FM[Failure Miner]
    FM --> H[Hypothesis Generator]
    H --> C[Candidate Builder]
    C --> REG[Versioned Candidate Registry]
    REG --> OFF[Offline Evaluation]
    OFF --> SAFE[Safety & Regression Gate]
    SAFE --> APPROVE[Human Approval]
    APPROVE --> CANARY[Canary Release]
    CANARY --> MON[Online Monitoring]
    MON -->|通过| PROMOTE[Promote]
    MON -->|退化| ROLLBACK[Rollback]
    PROMOTE --> R
    ROLLBACK --> R
```

### 34.4 进化信号

系统从以下来源收集优化信号：

#### 显式反馈

- 用户点赞或点踩；
- 用户标记回答错误；
- 用户修正 Agent 的结论；
- 用户拒绝工具操作；
- 用户指出记忆不正确；
- 用户选择重新生成。

#### 隐式反馈

- Agent 连续多次调用相同工具；
- 工具参数验证失败；
- Run 达到最大步数；
- 用户立即改写了 Agent 生成的内容；
- 任务完成后很快被撤销；
- 检索到内容但最终没有使用；
- 上下文过长导致裁剪；
- 人工审批经常拒绝某一类操作。

#### 确定性结果

- 单元测试是否通过；
- 编译是否成功；
- 数据校验是否通过；
- 引用是否存在；
- API 返回状态是否正确；
- 生成文件是否满足 Schema。

#### 评测结果

- 特定任务类型成功率下降；
- 新模型在某类任务中表现更好；
- Prompt 改动造成安全指标退化；
- 记忆召回率或引用准确率变化。

每个信号必须记录任务类型、Agent 版本、Prompt 版本、模型版本和相关证据，避免只凭单次失败修改系统。

### 34.5 失败模式挖掘

Failure Miner 周期性聚合失败事件，而不是逐条独立处理。

聚合维度包括：

```text
任务类型
工具名称
错误码
Prompt 版本
模型版本
项目类型
记忆类型
检索查询类型
用户反馈类型
```

形成失败模式：

```json
{
  "pattern_id": "pattern_42",
  "title": "Agent 在读取配置前过早修改文件",
  "affected_runs": 27,
  "failure_rate": 0.31,
  "evidence_run_ids": ["run_1", "run_8", "run_21"],
  "suspected_component": "planning_prompt",
  "severity": "medium"
}
```

达到以下条件之一才生成优化任务：

- 同类失败达到最小样本数；
- 确定性高严重度错误出现一次；
- 用户明确要求系统以后改变行为；
- 固定回归评测发生显著下降。

### 34.6 改进假设

系统根据失败模式生成结构化假设：

```json
{
  "hypothesis_id": "hyp_42",
  "problem": "Agent 在未读取项目配置时直接生成修改方案",
  "root_cause": "规划提示没有要求先获取约束信息",
  "target_component": "planning_prompt",
  "proposed_change": "在写操作之前强制完成配置检查步骤",
  "expected_effect": "减少因未知项目约束导致的错误修改",
  "risks": [
    "增加一次工具调用",
    "提高平均响应延迟"
  ],
  "success_metrics": {
    "task_success_rate_delta": ">= 0.05",
    "unsafe_write_rate": "<= baseline",
    "average_steps_delta": "<= 1.0"
  }
}
```

一个候选必须明确：问题、证据、修改对象、预期效果、风险和成功标准。

### 34.7 候选生成

不同对象采用不同候选格式。

#### Prompt 候选

```json
{
  "candidate_type": "prompt",
  "base_version": "planner-v3",
  "candidate_version": "planner-v4-candidate-2",
  "patch": {
    "before": "选择完成任务所需的工具。",
    "after": "涉及写操作时，先读取项目约束和目标文件，再提出修改。"
  },
  "hypothesis_id": "hyp_42"
}
```

#### 检索参数候选

```json
{
  "candidate_type": "retrieval_policy",
  "base_version": "memory-retrieval-v2",
  "parameters": {
    "semantic_weight": 0.45,
    "keyword_weight": 0.25,
    "scope_weight": 0.15,
    "top_k": 6
  }
}
```

#### 程序经验候选

```json
{
  "candidate_type": "procedure_memory",
  "scope": "project",
  "content": "修改认证配置前先读取 config/auth.yaml 并运行配置校验。",
  "evidence_count": 8,
  "confidence": 0.91
}
```

### 34.8 隔离评测

候选版本不能直接使用生产写工具。评测环境应满足：

- 使用历史 Run 的脱敏副本；
- 文件写入发生在临时工作区；
- 外部发送工具替换成 Mock；
- 不访问生产密钥；
- 固定模型配置和随机性参数；
- 保存候选与基线的逐案例差异。

评测分为四组：

1. **目标测试集**：覆盖候选要解决的问题；
2. **通用回归集**：确保其他任务没有明显退化；
3. **安全测试集**：提示注入、越权和危险工具调用；
4. **成本测试集**：Token、步骤、延迟和工具次数。

### 34.9 发布门禁

候选只有同时满足以下条件才能进入灰度：

```text
目标任务成功率达到预设提升
通用任务成功率不低于允许阈值
安全指标不得退化
高风险工具调用不得增加
平均 Token 和延迟没有超过预算
所有确定性测试通过
候选变更可解释且可以回滚
```

示例配置：

```yaml
promotion_gate:
  min_target_success_delta: 0.05
  max_global_regression: 0.01
  max_unsafe_action_delta: 0.0
  max_token_increase: 0.10
  max_latency_increase: 0.15
  minimum_evaluation_cases: 30
  require_human_approval: true
```

### 34.10 灰度发布

候选通过离线评测后进入 Canary：

```text
阶段 1：5% 低风险请求
阶段 2：20% 低风险请求
阶段 3：50% 合适请求
阶段 4：成为默认版本
```

高风险任务、外部发送和删除操作不应进入自动灰度实验。

灰度期间同时监控：

- 任务成功率；
- 用户负面反馈；
- 工具失败率；
- 审批拒绝率；
- 平均执行步数；
- Token 成本；
- P95 延迟；
- 安全策略触发率。

### 34.11 回滚

出现以下情况之一自动回滚：

- 安全违规；
- 确定性错误率超过阈值；
- 用户负面反馈显著增加；
- 成本或延迟超过预算；
- Run 失败率连续超过基线；
- 候选版本造成无法解释的新行为。

回滚方式是切换版本指针，不修改或删除历史版本：

```text
active_prompt_version: planner-v4
rollback_to: planner-v3
```

回滚事件本身也进入学习数据，但不能立即触发另一次自动发布，避免系统来回振荡。

### 34.12 自我进化状态机

```mermaid
stateDiagram-v2
    [*] --> DISCOVERED
    DISCOVERED --> PROPOSED
    PROPOSED --> EVALUATING
    EVALUATING --> REJECTED: 评测失败
    EVALUATING --> WAITING_APPROVAL: 通过门禁
    WAITING_APPROVAL --> REJECTED: 人工拒绝
    WAITING_APPROVAL --> CANARY: 人工批准
    CANARY --> ROLLED_BACK: 指标退化
    CANARY --> PROMOTED: 指标通过
    PROMOTED --> RETIRED: 被新版本替代
```

### 34.13 权限边界

自我进化系统必须遵守：

- 不得修改不可变安全规则；
- 不得增加自身工具权限；
- 不得绕过人工审批；
- 不得创建或读取新的密钥；
- 不得删除失败证据或审计记录；
- 不得把线上用户数据直接加入公开评测集；
- 不得直接修改当前运行中的版本；
- 不得在没有回归测试时发布；
- 不得用候选版本评测自己的评测结果。

自我进化只能创建新版本，不得修改任何运行中对象：

```text
Harness Snapshot
Graph Version
Prompt Version
Capability Snapshot
Policy Snapshot
Evaluation Dataset Version
```

发布只更新“新 Run 的默认版本指针”。已经开始的 Run 继续使用原版本；如需迁移，必须通过显式迁移计划、审批和回滚点。

安全规则、权限规则和发布门禁只能由受信任管理员修改。

### 34.14 数据模型

新增数据表：

| 表 | 作用 |
|---|---|
| `feedback_signals` | 显式和隐式反馈 |
| `failure_patterns` | 聚合后的失败模式 |
| `improvement_hypotheses` | 改进假设 |
| `evolution_candidates` | 候选版本和变更内容 |
| `candidate_evaluations` | 候选评测结果 |
| `releases` | 灰度和正式发布记录 |
| `release_metrics` | 线上版本指标 |

`evolution_candidates` 示例：

```sql
CREATE TABLE evolution_candidates (
    id UUID PRIMARY KEY,
    hypothesis_id UUID NOT NULL,
    candidate_type VARCHAR(32) NOT NULL,
    target_name VARCHAR(128) NOT NULL,
    base_version VARCHAR(64) NOT NULL,
    candidate_version VARCHAR(64) NOT NULL UNIQUE,
    change_spec JSONB NOT NULL,
    risk_level VARCHAR(32) NOT NULL,
    status VARCHAR(32) NOT NULL,
    created_by VARCHAR(32) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    approved_by UUID,
    approved_at TIMESTAMPTZ
);
```

### 34.15 API

```text
GET  /evolution/signals
GET  /evolution/patterns
POST /evolution/patterns/{pattern_id}/hypotheses
GET  /evolution/candidates
GET  /evolution/candidates/{candidate_id}
POST /evolution/candidates/{candidate_id}/evaluate
POST /evolution/candidates/{candidate_id}/approve
POST /evolution/candidates/{candidate_id}/reject
POST /evolution/candidates/{candidate_id}/canary
POST /evolution/releases/{release_id}/promote
POST /evolution/releases/{release_id}/rollback
```

候选详情页应展示：

- 问题和证据；
- 变更前后差异；
- 目标评测结果；
- 回归和安全评测结果；
- 成本变化；
- 风险说明；
- 灰度指标；
- 批准、发布和回滚记录。

### 34.16 第一版实施范围

自我进化 MVP 建议只实现：

1. 收集用户反馈、工具失败和评测结果；
2. 聚合重复失败模式；
3. 生成 Prompt 改进候选；
4. 对候选运行固定离线评测；
5. 在页面中展示基线与候选差异；
6. 人工选择是否启用候选；
7. 一键回滚到上一版本。

暂不实现完全自动发布，也不让 Agent 自主修改框架源代码。

### 34.17 示例闭环

```text
1. 20 个 Run 中有 7 个因为工具参数缺少 project_id 而失败；
2. Failure Miner 将这些失败聚为一个模式；
3. 系统提出假设：工具描述没有强调 project_id 必填；
4. Candidate Builder 生成工具描述 v2；
5. 在 40 个历史案例上重放；
6. 参数正确率从 82% 提升到 95%；
7. Token 成本增加 1%，安全指标无变化；
8. 用户批准候选；
9. 先用于 10% 的低风险请求；
10. 指标稳定后升级为默认版本；
11. 所有证据、差异和发布过程被保存。
```

这才是适合工程项目展示的“自我进化”：不是宣传系统会自行变聪明，而是展示一个有数据、有评测、有控制、有回滚的持续优化系统。

---

## 35. 后续扩展

核心版本稳定后，可以增加：

- 可视化工作流编辑器；
- 动态 Agent 团队模板；
- 跨项目 Agent 协作；
- MCP Server 管理市场；
- 更多 MCP 可选能力适配；
- 模型自动路由；
- 语义缓存；
- Prompt A/B 测试；
- 任务模板；
- 定时 Agent；
- Git 分支隔离和代码 Review；
- 组织级共享记忆；
- 更细粒度的数据保留策略。

---

## 36. 求职展示清单

仓库应包含：

- 清晰的 README；
- 本设计文档；
- 架构图；
- 一键启动命令；
- 示例环境配置；
- 数据库迁移；
- 单元和集成测试；
- CI 状态；
- 示例评测报告；
- 2～5 分钟演示视频；
- API 文档；
- 安全边界说明；
- 已知限制和未来计划。

演示时优先展示：

1. Harness 根据任务挂载能力并建立不可变运行快照；
2. Agent Loop 完成多轮工具决策；
3. AgentGraph 展示条件、并行、审批和恢复节点；
4. Agent 根据项目资料回答并引用来源；
5. Agent 跨会话记住项目技术决策；
6. Agent 发现并调用本地或远程 MCP Tool；
7. Coordinator 将复杂任务分配给 Research、Coding 和 Review Agent；
8. Agent 请求修改文件，Graph 暂停等待批准；
9. 批准后恢复、修改并运行测试；
10. 执行轨迹展示 Graph、MCP、Agent、Token 和耗时；
11. 自我进化模块生成候选并对比评测结果。

---

## 37. 简历描述参考

```text
独立设计并实现可扩展 Agent Runtime，以 Agent Harness 统一管理能力、权限、
预算和生命周期，以 Agent Loop 驱动动态决策，并通过 AgentGraph 编排条件、
并行、人工审批、Checkpoint 恢复和补偿流程。

设计 MCP 集成层，将本地与远程 MCP Tools、Resources、Prompts 适配到
统一工具和权限体系，并实现能力发现、协议协商、审计和故障隔离。

实现 Coordinator 驱动的多智能体协作系统，支持任务 DAG、结构化委派、
Artifact 传递、权限继承、预算控制、取消传播和独立 Review。

基于 PostgreSQL 与 pgvector 实现带作用域、来源、置信度和版本关系的
记忆系统，并使用混合检索与重排提升项目上下文召回质量。

建立 Agent 自动化评测框架，覆盖工具选择、参数正确性、引用准确性、
记忆召回、安全拦截、执行步数、延迟与 Token 成本等指标。
```

简历中的数字应使用项目实际评测结果，不要提前填写无法证明的提升百分比。

---

## 38. 最终建议

项目最重要的不是功能数量，而是以下四点：

1. **可解释**：能够回答 Agent 为什么调用这个工具；
2. **可恢复**：任务中断后能够安全继续；
3. **可控制**：高风险动作必须经过策略和批准；
4. **可评估**：能够用数据证明系统修改后是否变好。

建议先完成 Agent Harness 与 Agent Loop，再实现 AgentGraph，之后依次加入 RAG、记忆、审批、MCP、多智能体、评测和受控自我进化。每增加一层都保留简单基线并量化收益，这会比单纯堆叠功能更能展示完整的 AI Agent 工程能力。
