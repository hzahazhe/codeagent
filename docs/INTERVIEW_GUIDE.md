# RepoForge 校招面试指南（Agent / AI 应用开发岗）

这份指南帮你把 **RepoForge** 讲成一个“**真正懂工程治理、踩过真实大模型坑、有量化评测思维**”的校招高分项目。

> **核心原则**：面试官不反感你用 AI 辅助写代码，反感的是“**自己没跑通、不知道为什么这样设计、简历吹了没实现的功能**”。目前仓库内 **AST Code GraphRAG 四路检索、L1–L4 分层记忆、`contexts/` 九层防注入上下文引擎、复杂度路由器（Fast Path）、受控并行 Multi-Agent DAG、双模 MCP（stdio + Streamable HTTP）、租约心跳与僵死回收、以及受控自我进化** 均已接入生产主链路并有全栈自动化测试（后端 297 passed + 前端 16 passed）兜底——只讲你亲手跑通且吃透的闭环，稳扎稳打。

---

## 一、面试前必做的 3 件实操准备（强烈建议花 1~2 天完成）

1. **用自己的真实 API Key 跑通一次 `--mode live` 评测（成本不到 2 元）**
   - 申请一个 DeepSeek（`deepseek-chat`）或通义千问（`qwen-plus` + `text-embedding-v3`）的 API Key。
   - 运行：
     ```powershell
     $env:REPOFORGE_MODEL_PROVIDER="deepseek"
     $env:REPOFORGE_MODEL_NAME="deepseek-chat"
     $env:REPOFORGE_MODEL_API_KEY="你的真实Key"
     python scripts/run_benchmark.py --mode live --output docs/BENCHMARK_REPORT.md
     ```
   - 仔细看失败的 Case（Badcase）！面试官最爱问：“你跑真实模型时遇到过什么失败案例？怎么排查优化的？”——只要你亲自分析过 1~2 个真实 Badcase（比如模型没按 JSON 格式输出、或者改代码漏掉边界条件被 pytest 拦住后在 Repair Loop 里修好），真实感立刻拉满。

2. **初始化 Git 并跑通全量门禁，建一个干净的 GitHub 仓库**
   - 确认 `ruff check`、`pytest tests/`（297 passed）、`pnpm --filter web test --run`（16 passed）、`scripts/run_benchmark.py --mode smoke` 与 `--mode evolve` 全绿后再推送到自己的 GitHub。

3. **录一段 60~90 秒的演示录屏或准备好本地一键 Demo**
   - 展示：导入仓库 → 发起任务 → SSE 实时事件流 → 审批门暂停与批准 → Diff 查看与测试报告。

---

## 二、简历项目描述模板（可直接套用并替换为你的真实评测数字）

**RepoForge —— 可审计、可恢复的软件工程智能体平台**（Python / FastAPI / LangGraph / PostgreSQL+pgvector / Celery / React）

- **项目背景**：针对传统 Coding Agent 缺乏安全边界、长任务中断无法恢复、改动不可验证等问题，设计并实现了面向本地 Git 仓库的软件工程 Agent 平台，支持代码问答与端到端 Bug 修复。
- **Agent 工作流、复杂度路由、受控并行 Multi-Agent 与 Durable Execution**：基于 LangGraph 构建自适应软件变更状态图（13 注册节点），结合 `AsyncPostgresSaver` 与 `interrupt()/Command(resume=...)` 实现审批挂起与崩溃断点续跑；
  - 入口新增**零 LLM 成本复杂度路由器（`complexity_router`）**：明确单文件局部改动自动分流 **Fast Path**（跳过 `research_agent` 与 `plan_agent` 两轮 LLM，确定性合成计划并保留全部审批/测试/审查/验证闭环），复杂/跨模块任务走完整 **Full Path**；
  - 多文件已批准计划（`>=2` 文件）自动经 **`Coordinator` + `ParallelDAGExecutor`** 编译无环 `GraphFragment`，按拓扑波次与角色级 `asyncio.Semaphore`（`max_concurrency`）并发修改，强制执行**权限单调衰减交集**、`BudgetReservation`（含 `synthesis_reserve` 保底）与上游失败级联 `BLOCKED`；
  - 内置**确定性计划校验器**（核验 `modify` 目标存在性并拦截越权路径）、**Plan Scope Drift 越界守卫**、**有限次动态 Re-plan** 与带失败反馈注入的 Reflexion 自动修复闭环。
- **分层记忆系统（对标 Claude Code / Codex / Antigravity）**：将“确定性规则”与“概率性经验”解耦——L1 为工作记忆（Checkpoint + Context Compaction），L2 为仓库声明式规则层（自动加载 `REPOFORGE.md`/`AGENTS.md`/`CLAUDE.md` 与 `globs` 路径触发规则），L4 为 PostgreSQL+pgvector 跨任务经验库（`Candidate→8 步校验→Promote` 防投毒、`SUPERSEDED` 版本演化链、按类型半衰期时间衰减与结构化根因/踩坑沉淀）。
- **Agent Harness 治理、上下文防注入引擎与纵深沙箱**：封装统一执行外壳并接入 `ContextEngine`（九层预算裁剪、`<retrieved_context>` XML 闭合标签逃逸防御、`cache_friendly` 静态前缀缓存分离）与 `LoopStrategyRegistry`；实现 Token/工具/时间预算账本、**两阶段上下文窗口自动压缩（阶段 1 压冗长工具正文 + 阶段 2 按原子 `assistant+tool` 轮次归档，严格保持 `tool_call_id` 配对）**、连续 3 轮工具指纹死循环熔断与 `KEYED` 幂等去重；实现精准局部编辑工具 `workspace.edit_file`，结合 `git clone --local --no-hardlinks` 物理隔离、`PolicyEngine` 敏感路径拦截与 `shell=False` 白名单沙箱，保障高危操作零逃逸。
- **两阶段代码检索（含 AST Code GraphRAG）与多模型适配**：基于 Python AST + Tree-sitter 提取代码符号与静态调用/导入依赖图（`IMPORTS`/`CALLS`/`INHERITS`，零 LLM 抽取消耗与零幻觉证据边）及标签传播社区摘要，并发融合 FTS、向量、符号与 GraphRAG 四路召回（Weighted RRF）并经 `CodeAwareReranker` / `HttpReranker` 二阶段重排；基于 `httpx` 实现 OpenAI 兼容协议适配层（支持 DeepSeek/Qwen/Ollama），解决命名空间工具名映射、畸形参数自纠与 429/5xx 指数退避重试。
- **可观测、受控自我进化与自动化评测**：基于事件溯源实现 `GET /api/v1/runs/{run_id}/trace` 与自动信号提取；构建对标 `/learn` + Eval-Driven Gate 的受控自我进化闭环（失败模式挖掘 → 不可变安全红线硬校验 → `benchmark_repo` 真实评测门禁对比 → 审批后物化为 `.repoforge/rules/learned-*.md` 并支持 `.disabled` 秒级回滚）；单跳检索重排后 **Recall@1 60%→70%、Recall@3 80%→90%、Recall@5 100%、MRR 0.6833→0.8033**，多跳 Code GraphRAG 召回率 **100%**，安全拦截率 **100%**。

---

## 三、3 分钟项目口述结构（面试开场白）

1. **30 秒讲定位与痛点**：“我做的是一个面向本地代码仓库的软件工程 Agent，叫 RepoForge。市面上很多 Demo 只是调模型做 ReAct 聊天，一涉及真正改代码、跑测试就有三个痛点：怕改坏原仓库或泄露密钥、执行中途挂掉要重头烧 Token、改完好不好没法客观验证。”
2. **90 秒讲核心架构闭环**：“所以我按三层来拆：
   - **编排层**用 LangGraph + Postgres Checkpointer 跑状态机：入口先经零 LLM 复杂度路由器分流（明确单文件走 Fast Path 跳过调研规划两轮 LLM，中大型改动走 Full Path），改代码前必须停在 `interrupt()` 审批门，人批准后再用 `Command(resume=...)` 恢复；多文件计划自动触发 `Coordinator + ParallelDAGExecutor` 受控并行改码（带权限单调衰减与层级预算预留），测试或审查不通过会进 Repair Loop 最多自动修两轮；
   - **治理与执行层**做了统一的 `AgentHarness`，所有工具调用（含内置工具与双模 MCP 外部工具）都经过预算账本、上下文自动压缩、指纹死循环检测、写操作幂等键和 `PolicyEngine` 安检；命令执行强制 `shell=False` + 环境变量白名单，工作区用 `git clone --no-hardlinks` 物理隔离；
   - **检索与模型层**用 AST/Tree-sitter 建符号索引与静态依赖图（AST Code GraphRAG），FTS + 向量 + 符号 + GraphRAG 四路召回后用 Weighted RRF 融合 + 二阶段重排；模型层自己封装了 OpenAI 兼容协议，支持 DeepSeek/Qwen 等并处理了真实 Tool Calling 的各种边界问题。”
3. **60 秒讲评测与一个真实踩坑**：“最后我搭了自动化评测脚手架跑了检索消融和端到端测试。其中一个特别真实的踩坑是……”（直接接下面第 1 题的踩坑故事！）

---

## 四、校招面试官高频深挖 Top 13（附高分答题要点）

### Q1：你接入真实 LLM 做 Tool Calling 时，遇到过哪些只有真实 API 才会暴露的坑？
**高分回答（结合你项目里的真实修复）**：
1. **多轮消息协议严格校验**：早期框架在工具返回后只追加 `role="tool"`，漏掉了前置带 `tool_calls` 的 `assistant` 消息和 `tool_call_id`，用离线 Mock 测不出来，一接真实 OpenAI/DeepSeek API 直接报 HTTP 400。我补齐了 `ModelMessage.tool_calls` 与 `tool_call_id`，并写了 `httpx.MockTransport` 单测锁死序列化格式。
2. **命名空间工具名被 API 拒绝**：内部工具命名是 `workspace.write_file`，但不少 OpenAI 兼容网关要求函数名满足 `^[a-zA-Z0-9_-]+$` 不允许点号。我在 Provider 边界做了 `.` ↔ `__` 的双向无损映射，既保住内部命名空间清晰，又兼容各家模型。
3. **畸形 JSON 参数与限流抖动**：模型偶发输出不合法 JSON 或被 Markdown 代码块包裹，直接 `json.loads` 崩溃会浪费整条链路；我在解析层捕获 `parse_error` 包装成 `role="tool"` 错误反馈回传模型让其下一轮自纠，并对 429/5xx 做了指数退避重试。

### Q2：LangGraph 的 `interrupt()` 暂停和 `Command(resume=...)` 恢复是怎么工作的？踩过什么坑？
**高分回答**：
- 执行到 `approval_gate` 调用 `interrupt(payload)` 时，LangGraph 会把当前 State 快照序列化写入 `AsyncPostgresSaver`（以 `thread_id` 为键）并抛出中断控制流，Worker 捕获 snapshot 的 `interrupts` 后把 Run 状态置为 `WAITING_APPROVAL` 并写审批记录。
- 用户审批后，Worker 用 `Command(resume={"approved": ...})` 重新 `ainvoke`，LangGraph 从 Postgres 加载上次 Checkpoint，从审批节点恢复执行（之前的调研、规划节点不会重跑），此时 `interrupt()` 直接返回 resume 值。
- **关键坑**：`approval_gate` 内部用 `Command(goto="coding_agent" | "finalize")` 做动态路由，图构建时**绝对不能**再加静态边 `add_edge("approval_gate", "coding_agent")`，否则用户点“拒绝”时 LangGraph 会并行走两条边，依然把代码改了。

### Q3：为什么代码检索要做“三路召回 + Weighted RRF”，而不是只用向量检索？
**高分回答**：
- 纯向量检索对精确符号名、错误码、下划线标识符（如 `calculate_total`、`AgentHarness`）表现并不稳；纯全文检索对自然语言语义表达（如问 “order creation” 对应 `create_order`）会漏召回；符号检索则能直接定位函数/类定义。
- 为什么用 **RRF** `score = Σ weight_i / (k + rank_i)`（`k=60`）而不是直接加权求和？因为 `ts_rank`、余弦相似度、符号匹配分的**量纲和分布完全不同**，直接相加容易被某一路的极端值支配，RRF 基于排名融合对分数尺度不敏感，且多路共同命中的结果会被自然推到前排。
- 为什么 PostgreSQL FTS 选 `'simple'` 配置而不是 `'english'`？因为 `'english'` 会做英文词干化与停用词过滤，破坏代码标识符，`'simple'` 保留原始词形更适合代码检索。

### Q4：你的检索消融实验发现了什么现象？怎么优化的？
**高分回答**：
- 在 `benchmark_repo` 10 条问答用例上，最初 `lexical_only` / `hybrid_rrf` 的 Recall@1 只有 60%、Recall@3 为 80%、MRR 为 0.6833。排查 Badcase 后发现，漏召回主要来自自然语言词形与代码标识符失配（例如 `"creation"` ↔ `create_order`、`"authenticated"` ↔ `authenticate`、`"notification"` ↔ `notify`）。
- 为此我在 RRF 粗排后增加了可插拔的二阶段重排层：`CodeAwareReranker`（轻量词干归一化 + 前缀模糊对齐 + 路径/AST 符号/正文多信号融合）与可对接 BGE-Reranker 等 Cross-Encoder API 的 `HttpReranker`（超时自动降级回 RRF）。
- 消融实验实测：`hybrid_rrf_rerank` 将 **Recall@1 从 60% 提升到 70%、Recall@3 从 80% 提升到 90%、Recall@5 提升到 100%、MRR 从 0.6833 提升到 0.8033**。

### Q5：Coding Agent 改代码时如何避免把大文件改坏？长程多轮工具调用爆上下文怎么解决？
**高分回答**：
1. **三层文件修改工具选型**：整文件 `write_file` 在大文件上容易触发模型省略截断，手写 unified diff（`apply_patch`）又经常算错行号导致 `git apply` 失败；因此我新增了 **`workspace.edit_file`**（精确 Search-and-Replace），强制唯一性校验，若命中多处则直接返回精确行号列表要求模型补充上下文，大幅提升修改成功率；
2. **上下文窗口自动压缩（Context Compaction）**：在 `AgentHarness` 每次推理前估算上下文 Token，超阈值时自动压缩早期冗长 `tool` 观测输出并保留前 220 字摘要，同时**严格保护 `system` + 首条 `user` 目标、尾部热点消息，且绝不拆散 `assistant(tool_calls)` 与对应 `tool` 消息配对**，并发射 `agent.context_compacted` 事件量化节省 Token 数。

### Q6：Agent 陷入工具调用死循环、或者反复重写同一个文件怎么办？
**高分回答**：
- 在 [harness.py](file:///D:/dnw/agent/dsh-fanzhongli/dsh/packages/repoforge_core/src/repoforge_core/agents/harness.py) 里做了三层防护：
  1. **工具调用指纹检测**：对每轮所有 tool_calls 按“工具名 + `sort_keys=True` 规范化 JSON 参数”计算 SHA-1 指纹，连续 3 轮指纹一致直接熔断并抛出 `agent.loop_detected` 事件；
  2. **幂等键（`IdempotencyKind.KEYED`）**：写文件/打补丁类工具按参数算幂等键，重复调用直接复用缓存结果而不重复产生副作用；
  3. **多维预算账本（`BudgetLedger`）**：对 Token、工具调用次数、墙钟时间、费用设置硬上限，超限优雅退出。

### Q7：如何保证 Agent 不会破坏用户原仓库或泄露本机密钥？
**高分回答（纵深防御 Defense in Depth）**：
1. **工作区物理隔离**：用 `git clone --local --no-hardlinks` 而非普通 `git clone`，因为本地默认克隆会用硬链接共享磁盘对象，原地写入可能污染原文件，`--no-hardlinks` 保证完全物理拷贝隔离；
2. **策略层拦截**：`PolicyEngine` 在工具执行前按风险等级（READ/WRITE/EXECUTE/NETWORK）和黑名单拦截破坏性工具及 `.env` / `.git/config` / `.aws/credentials` / `..` 路径穿越（包括 unified diff 补丁中的敏感目标路径），审批后沙箱模式强制 `deny_network=True` 断网；
3. **执行层沙箱**：`ProcessRunner` 强制 `shell=False` + argv 数组杜绝命令注入，只允许白名单可执行文件（`pytest`/`git`/`ruff` 等），并严格过滤环境变量（`ENV_ALLOWLIST`），防止把宿主的 `REPOFORGE_MODEL_API_KEY` 或 `DATABASE_URL` 透传给被测代码。

### Q8：为什么引入 Celery + Outbox 模式？API 直接调 LangGraph 不行吗？
**高分回答**：
- Agent 一次 Run 耗时几十秒到数分钟且包含多次外部 LLM IO，不能阻塞 FastAPI HTTP 请求，必须异步化到 Celery Worker，并按 `agent_runs` / `indexing` / `evaluations` / `maintenance` 分队列隔离，避免大仓库索引拖慢实时 Agent 任务。
- 引入 **Outbox 模式**是为了解决“写 PostgreSQL 创建 Run”与“往 Redis Broker 投递 Celery 任务”的跨系统双写一致性问题：业务事务内顺带写一条 `outbox_messages` 待办，由定时任务 `relay_outbox` 保证“至少一次”投递，防止数据库提交成功但 Redis 瞬断导致任务永久卡在 `QUEUED`。

### Q9：SSE 实时推送为什么用短事务轮询 DB 而不是直接长连 Redis Pub/Sub？怎么支持断线重连？
**高分回答**：
- 每个 Run 事件在写入 `run_events` 时都有单调递增的 `seq`；前端断线重连时带 `Last-Event-ID`（服务端同时兼容 `last_event_id` 和 `last-event-id`），服务端先补发 `seq > last_sent` 的历史事件再持续追新。
- SSE 长连接里**绝不长期持有单个数据库 Session**，而是每次查询开短生命周期 `AsyncSessionLocal()`，查完立刻释放回连接池，防止几十个浏览器标签页就把 Postgres 连接池打满；同时每 15 秒发 `: heartbeat` 保活防 Nginx/代理超时断开。
- 演进方向：高并发场景可改为“先查 DB 补历史 + 再切 Redis Pub/Sub 实时推增量（按 `seq` 去重）”。

### Q10：测试阶段为什么不是让 LLM 自己决定跑不跑测试、自己说通没通过？
**高分回答**：
- LLM 存在幻觉风险，不能让它“自证清白”。所以我在 `test_agent` 节点里由**确定性系统代码**直接通过沙箱执行 `workspace.run_tests`，拿到真实的进程 `exit_code`、`stdout`、`stderr`；只有测试真失败时，才把截断后的报错尾部喂给 `test_agent` 做根因分析并路由回 `coding_agent` 进行修复；最后还要过 `ResultVerifier` 确认 Diff、测试报告、审查结论齐全才允许置为 `SUCCEEDED`。

### Q11：MCP 系统在你这个项目里是如何做到生产级安全落地的？
**高分回答**：
- **服务端（`apps/repository_mcp`）**：同时支持 `stdio`（本地客户端）与 `Streamable HTTP`（`POST /mcp` + `GET /health`，Docker Compose 容器化默认模式，解决容器无 stdin 的 CrashLoop）；暴露 6 个受控工具及 `resources/list` + `resources/read` 协议；所有 `tools/call` 与 `resources/read` 统一走 `PolicyEngine` 拦截 `.env`/`.git/config`/`.ssh/` 并复用 `WorkspaceToolExecutor`，与内部 Agent 保持 100% 一致的安检标准。
- **客户端与桥接（`repoforge_core.mcp`）**：`MCPClientManager` 实现真实双模传输（`asyncio.create_subprocess_exec` + `httpx.AsyncClient`）、强制工具描述 ANSI/Bidi 纵深清洗防隐形提示词注入、`MCPCapabilitySnapshot` 漂移检测（`CAPABILITY_DRIFT` 熔断）、自动风险分级（`infer_mcp_tool_risk`）以及 `MCPToolBridge`，通过 `REPOFORGE_MCP_SERVERS_JSON` 接入 Worker / LangGraph / `AgentHarness`，所有外部工具同样过 `PolicyEngine` 审批与超时熔断。

### Q12：为什么要引入复杂度路由器（Fast Path）和受控并行 Multi-Agent DAG？怎么防止多智能体失控？
**高分回答**：
- **Fast Path 解决“杀鸡用牛刀”**：固定 11 节点对“改单个已知文件的一行逻辑”耗时耗 Token。我在 `retrieve_context` 后加了**零 LLM 成本**的 `complexity_router`（`classify_task_complexity`）：仅当需求简短、不含跨模块/重构关键词、且明确指定唯一物理存在且非敏感文件时，走 `fast_plan` 跳过 `research_agent` + `plan_agent` 两轮 LLM；但依然完整保留 `plan_verifier` → `approval_gate` → `coding_agent` → `test_agent` → `review_agent` → `result_verifier` 安全底线，**提速降本但不牺牲安全性**。
- **受控并行 Multi-Agent DAG 解决“多文件串行慢且易失控”**：当已批准计划涉及 `>=2` 个独立文件（且处于首轮编码）时，`coding_agent` 将计划拆解为每个文件一个子任务（支持 `depends_on` 跨文件依赖），经 `Coordinator.validate_and_compile()` 校验无环与角色合法性后，交由 `ParallelDAGExecutor` 执行，通过**四重硬护栏**防止多智能体失控：
  1. **拓扑波次 + 角色级并发信号量**：同波次无依赖任务 `asyncio.gather` 真并发，同时受 `RoleSpec.max_concurrency` 限制并发扇出；
  2. **权限单调衰减（Monotonic Attenuation）**：执行前计算 `parent_run ∩ role_spec ∩ task_scope` 工具交集并通过 `allowed_tools_override` 下传 `AgentHarness`，子 Agent 绝无法提权；
  3. **层级预算预留（`BudgetReservation` + `synthesis_reserve`）**：编译期预先锁死汇总保底预算，子任务按预留上限运行并实时扣减，防子任务耗光总预算导致无法收尾；
  4. **上游失败级联阻断**：某波任务失败时，下游依赖任务直接标记为 `TaskStatus.BLOCKED` 跳过执行，绝不浪费 Token。

### Q13：你的数据库层和上下文引擎在生产化改造中排过哪些真实大坑？
**高分回答**：
1. **ORM 枚举与 PostgreSQL 迁移错配**：SQLAlchemy 裸写 `Enum(MyStrEnum)` 默认发送大写成员名（`'QUEUED'`）和无下划线类型名（`runstatus`），接真实 PG 立刻报 `InvalidTextRepresentation`；我封装 `pg_enum()` 统一绑定蛇形类型名与小写 `.value`，并写反射单测锁死 15 个枚举列与迁移 100% 一致。
2. **Celery `asyncio.run()` 跨事件循环连接池崩溃**：Celery 任务反复新建/关闭 Event Loop，若复用常规连接池会在第 2 次任务报 `Event loop is closed`；我让 Worker 在 `worker_init` / `worker_process_init` 自动切 `NullPool` 并在 `_run_async()` 收尾 `dispose_engine()`，同时给 API 池加 `pool_pre_ping=True` 与 `pool_recycle=1800`，再配合 180s 租约心跳续租与 Beat 每 60s 僵死 Run 自动回收。
3. **表达式 GIN 索引失效**：SQLAlchemy 写 `func.to_tsvector("simple", ...)` 会把 `"simple"` 当绑定参数 `$1` 导致 PG 规划器不走 `to_tsvector('simple', ...)` 表达式 GIN 索引；改为 `literal_column("'simple'")` 后精确命中索引，并补齐了 `0004_performance_indexes`（Outbox 未发布部分索引、`memories` GIN/HNSW/精确键索引等）。
4. **上下文防注入逃逸与 Prompt Cache**：在 `ContextEngine` 中强制转义不可信数据里的 `</document>` / `</retrieved_context>` 防 XML Breakout 注入，把 `tool_results` 也纳入不可信隔离；开启 `cache_friendly=True` 将静态安全规则与 L2 仓库规则固定在 `system` 前缀吃满 KV Cache，超长会话由 Harness 两阶段压缩（按原子 `assistant+tool` 轮次归档）守住窗口上限。
