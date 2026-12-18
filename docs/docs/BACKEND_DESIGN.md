# RepoForge 后端详细设计

> 文档状态：Implementation Baseline v1.0  
> 更新日期：2026-10-26  
> 技术基线：[TECH_STACK.md](./TECH_STACK.md)  
> 产品基线：[REPOFORGE_PROJECT_DESIGN.md](../REPOFORGE_PROJECT_DESIGN.md)

---

## 1. 目标与边界

后端需要同时满足：

- 管理仓库、任务、运行、审批、评测和记忆；
- 持久化执行 AgentGraph，并在进程崩溃后恢复；
- 隔离模型流式展示与结构化控制决策；
- 统一调度本地工具、MCP 工具和专业 Agent；
- 对代码写入、命令执行和网络访问实施策略控制；
- 为前端提供 REST 快照和可续传 SSE 事件；
- 在个人项目复杂度下保持模块边界，未来可以拆服务。

MVP 后端不是：完整云 IDE、任意 shell 托管平台、通用 BPM 引擎、通用知识图谱或大规模多租户 SaaS。

## 2. 进程架构

### 2.1 API 进程

职责：

- REST API 与 OpenAPI；
- 参数校验、身份上下文、资源权限；
- 创建命令和 Job；
- 查询 read model；
- SSE 订阅、事件补读和心跳；
- 审批操作；
- health/readiness。

API 进程不执行长时间索引、模型调用、测试或 Graph。

### 2.2 Celery Worker 进程

职责：

- 从 Redis broker 消费显式路由的 Celery task；
- 执行 RepositoryIndex、AgentRun、MemoryConsolidation、Evaluation 和 OutboxRelay；
- 运行 Agent Harness、Agent Loop 和 AgentGraph；
- 调用模型、工具、MCP、Git 和沙箱；
- 记录事件、checkpoint、artifact 和 usage；
- 对超时、取消、重试和孤儿任务进行处理。

MVP 使用 Celery prefork pool，默认并发 2。长任务设置 `worker_prefetch_multiplier=1`；只有完成了幂等保护的任务才使用 `acks_late=True`。代码写任务按 workspace 加 PostgreSQL advisory lock，防止两个 Run 同时修改同一工作区。Flower 仅用于运维观察，不能作为产品状态源。

### 2.3 Redis 进程

职责：

- Celery broker；
- Celery 短期 result backend/运维元数据；
- API 查询短缓存和限流；
- Run event 的 Pub/Sub 唤醒。

Redis 不保存正式 Run 状态、Graph checkpoint、审批、事件历史或记忆。Redis 数据丢失后，系统可从 PostgreSQL 恢复业务状态；未发布的任务由 transactional outbox 重新投递。

### 2.4 Repository MCP 进程

职责是暴露受控的仓库读写能力，不持有 Agent 业务状态。它只接受经过认证的内部调用，执行前仍检查 workspace root、capability 和 path。

## 3. 模块化单体

```text
packages/repoforge_core/
├─ shared/
│  ├─ domain/             # Entity、Value Object、DomainEvent
│  ├─ application/        # UoW、clock、id、errors、pagination
│  └─ infrastructure/     # db、telemetry、security、config
├─ repositories/
│  ├─ domain/
│  ├─ application/
│  └─ adapters/
├─ indexing/
├─ retrieval/
├─ tasks/
├─ runs/
├─ graphs/
├─ agents/
├─ tools/
├─ approvals/
├─ memory/
├─ evaluations/
└─ artifacts/
```

每个业务模块内部使用：

```text
domain <- application <- adapters
```

禁止：

- 领域层导入 FastAPI、SQLAlchemy、MCP SDK 或模型 SDK；
- 模块绕过应用服务直接改其他模块的数据表；
- 路由直接执行 SQL、Git 或模型调用；
- Agent 节点直接提交数据库事务。

跨模块读取通过 query service，跨模块写入通过 application command 或 domain event。

## 4. 核心领域模型

### 4.1 聚合与关系

```text
Repository 1──* RepositoryRevision 1──* CodeChunk/Symbol/Reference
    │
    └──* Task 1──* Run ──* RunEvent
                       ├──* NodeExecution
                       ├──* ToolCall
                       ├──* Approval
                       ├──* Artifact
                       └──* MemoryCandidate

EvaluationSuite 1──* EvaluationCase 1──* EvaluationResult
```

### 4.2 ID 和时间

- 主键使用 UUIDv7，便于时间排序；
- 所有数据库时间为 `timestamptz` UTC；
- API 输出 RFC 3339 UTC；
- 展示时由前端转换本地时区；
- 领域逻辑通过 `Clock` 注入，测试不直接调用系统时间。

### 4.3 Run 状态

```text
QUEUED
  └─ RUNNING
      ├─ WAITING_APPROVAL ──► RUNNING
      ├─ PAUSED ────────────► RUNNING
      ├─ SUCCEEDED
      ├─ FAILED
      └─ CANCELLED
```

规则：

- 所有迁移由 `RunStateMachine` 验证；
- 终态不可逆；
- `WAITING_APPROVAL` 必须包含未决 approval；
- `SUCCEEDED` 必须具有 Result Verifier 的通过记录；
- 取消是协作式：先写 `cancel_requested_at`，Worker 在安全点确认；
- 状态与对应事件在同一事务提交。

### 4.4 NodeExecution 状态

`PENDING → READY → RUNNING → {SUCCEEDED, FAILED, SKIPPED, WAITING}`。

每次重试创建新的 `attempt_no`，不覆盖旧证据。节点结果引用 artifact，而不是把大文本直接塞入 JSON 状态。

## 5. 数据库详细设计

### 5.1 关键表

| 表 | 关键字段 | 说明 |
|---|---|---|
| `repositories` | id, owner_id, name, source_path, default_branch, status | 仓库登记 |
| `repository_revisions` | id, repository_id, commit_sha, parser_version, indexed_at | 可复现索引版本 |
| `files` | revision_id, path, language, content_hash, size | 文件目录 |
| `symbols` | revision_id, file_id, kind, name, qualified_name, span | 代码符号 |
| `symbol_edges` | revision_id, source_symbol_id, target_key, edge_type | 定义/引用/调用边 |
| `code_chunks` | revision_id, file_id, symbol_id, text, token_count, embedding | 检索块 |
| `tasks` | id, repository_id, type, title, request, constraints | 用户目标 |
| `runs` | id, task_id, graph_version, langgraph_thread_id, status, budgets | 一次执行 |
| `background_tasks` | id, run_id, celery_task_id, kind, status, attempts, last_error | Celery 任务业务投影 |
| `node_executions` | id, run_id, node_key, attempt_no, status, input_ref, output_ref | 节点执行记录 |
| `run_events` | id, run_id, seq, type, payload, visibility, created_at | 追加式事件 |
| `tool_calls` | id, run_id, node_execution_id, tool_name, risk, args_redacted, status | 工具审计 |
| `approvals` | id, run_id, action_hash, status, requested_by, decided_by | 人工审批 |
| `artifacts` | id, run_id, type, uri, sha256, metadata | Diff、日志、报告 |
| `memories` | id, scope, subject_key, type, content, embedding, confidence | 已晋升记忆 |
| `memory_candidates` | id, run_id, evidence_ref, proposed_content, status | 待验证记忆 |
| `memory_entities` | id, scope, type, canonical_name, external_ref, confidence | 轻量记忆图实体 |
| `memory_relations` | subject_id, predicate, object_id, confidence, revision | 带证据的记忆关系 |
| `evaluation_*` | suite/case/run/result | 评测数据 |
| `outbox_messages` | id, topic, key, payload, published_at | 外部集成 outbox |

### 5.2 `run_events`

建议约束：

```sql
CREATE TABLE run_events (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    seq bigint NOT NULL,
    type text NOT NULL,
    payload jsonb NOT NULL,
    visibility text NOT NULL DEFAULT 'user',
    schema_version integer NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, seq)
);
CREATE INDEX ix_run_events_cursor ON run_events(run_id, seq);
```

`seq` 在锁定 run 行的事务中分配。事件不可更新；需要纠正时追加新事件。事件 payload 仅保存可审计元数据和小数据，大型输出写 artifact。

### 5.3 Celery 投递与 transactional outbox

创建 Run 时不能先提交 PostgreSQL 再裸调用 Celery，否则 API 在两步之间崩溃会产生永远不执行的 Run。采用 transactional outbox：

```text
DB transaction
  ├─ INSERT runs
  ├─ INSERT run_events(run.queued)
  └─ INSERT outbox_messages(topic='agent.run.requested')
COMMIT
  ↓
Outbox Relay → Celery apply_async(task_id=deterministic_uuid)
  ↓
mark outbox published
```

Outbox Relay 可以由独立 Celery Beat 周期任务或 API 内后台 relay 触发，但只有数据库行锁抢到消息的实例能发布。`celery_task_id` 由 outbox id 确定，重复发布时 Worker 仍通过业务幂等键防止重复副作用。

队列划分：

| Queue | Task | 特征 |
|---|---|---|
| `agent_runs` | `repoforge.run_graph` | 长任务、并发低、late ack |
| `indexing` | `repoforge.index_repository` | CPU/IO 混合、可重建 |
| `evaluations` | `repoforge.run_evaluation` | 批量、低优先级 |
| `maintenance` | outbox、清理、记忆压缩 | 短任务、定时 |

Celery 配置基线：

```python
task_serializer = "json"
accept_content = ["json"]
result_serializer = "json"
timezone = "UTC"
task_track_started = True
worker_prefetch_multiplier = 1
task_soft_time_limit = 1800
task_time_limit = 1860
broker_transport_options = {"visibility_timeout": 7200}
```

规则：

- `run_graph`、索引和评测入口必须幂等；
- `acks_late=True` 只用于已完成幂等设计的任务；
- Celery retry 处理 broker、数据库短断等任务级暂时故障；
- LangGraph 节点 retry 处理模型/工具的节点级暂时故障；同一异常只能由一层负责重试；
- 重试使用有限次数、exponential backoff 和 jitter；
- Celery task 参数只传 ID，不传大型上下文、代码或 secret；
- Worker 启动后从 PostgreSQL读取 Run 和 checkpoint；
- Redis result 只用于短期运维，产品 API 查询 `background_tasks`/`runs`；
- Flower 只读监控，不用于人工修正业务状态。

### 5.4 向量列

embedding 维度由选定模型配置确定，不写死在领域代码中。迁移阶段创建相应 `vector(n)` 列。索引规模较小时先做 exact search；达到评测确认的阈值后再创建 HNSW。任何索引切换必须比较 recall、延迟和内存。

### 5.5 并发控制

- 业务聚合含 `version` 做 optimistic concurrency；
- 审批使用唯一 `action_hash` 防重复决定；
- 幂等 POST 读取 `Idempotency-Key`；
- 运行事件使用 `(run_id, seq)` 唯一约束；
- Celery 入口使用 `(kind, idempotency_key)` 唯一约束；
- repository indexing 使用 `(repository_id, commit_sha, parser_version)` 唯一约束；
- workspace 写操作使用 PostgreSQL advisory lock + 文件系统锁双层保护。

## 6. REST API

统一前缀 `/api/v1`，JSON 字段使用 `snake_case`。错误格式：

```json
{
  "error": {
    "code": "approval_conflict",
    "message": "This action has already been decided.",
    "details": {"approval_id": "..."},
    "request_id": "..."
  }
}
```

### 6.1 端点清单

| Method | Path | 作用 |
|---|---|---|
| POST | `/repositories` | 导入本地仓库 |
| GET | `/repositories` | 仓库分页列表 |
| GET | `/repositories/{id}` | 仓库详情和索引状态 |
| POST | `/repositories/{id}/index-runs` | 发起索引 |
| GET | `/repositories/{id}/symbols` | 符号搜索 |
| POST | `/repositories/{id}/search` | 混合代码检索 |
| POST | `/tasks` | 创建任务 |
| GET | `/tasks/{id}` | 任务详情 |
| POST | `/tasks/{id}/runs` | 创建运行 |
| GET | `/runs/{id}` | 运行快照 |
| GET | `/runs/{id}/events` | SSE 事件 |
| POST | `/runs/{id}/cancel` | 请求取消 |
| POST | `/runs/{id}/resume` | 从合法暂停点恢复 |
| GET | `/runs/{id}/artifacts` | Artifact 列表 |
| GET | `/artifacts/{id}/content` | 受控读取 artifact |
| GET | `/runs/{id}/approvals` | 审批列表 |
| POST | `/approvals/{id}/decision` | 批准/拒绝 |
| GET | `/runs/{id}/graph` | Graph 定义和执行投影 |
| GET | `/runs/{id}/memory` | 本次记忆候选和使用记录 |
| GET | `/evaluation-suites` | 评测集列表 |
| POST | `/evaluation-suites/{id}/runs` | 发起评测 |

### 6.2 分页

列表采用 cursor pagination：

```json
{
  "items": [],
  "next_cursor": "base64url-opaque",
  "has_more": false
}
```

cursor 是服务端签名的不透明值，包含稳定排序键，不允许前端拼装。

### 6.3 创建 Run 示例

请求：

```json
{
  "mode": "bug_fix",
  "base_revision": "a1b2c3...",
  "graph_key": "software_change_v1",
  "budgets": {
    "max_model_tokens": 120000,
    "max_tool_calls": 80,
    "max_wall_time_seconds": 1800,
    "max_cost_usd": 5.0
  }
}
```

响应 `202 Accepted`：

```json
{
  "run_id": "...",
  "status": "queued",
  "events_url": "/api/v1/runs/.../events"
}
```

Run、首个 event 和 outbox message 在同一事务创建；Outbox Relay 将消息可靠发布到 Celery。

## 7. SSE 协议

### 7.1 连接

```http
GET /api/v1/runs/{run_id}/events
Accept: text/event-stream
Last-Event-ID: 142
```

事件格式：

```text
id: 143
event: node.output.delta
data: {"schema_version":1,"run_id":"...","node_key":"research","text":"..."}

```

### 7.2 事件类别

| 类别 | 示例 | 是否驱动控制状态 |
|---|---|---|
| lifecycle | `run.started`, `run.completed` | 是，由持久状态产生 |
| node | `node.started`, `node.completed` | 是 |
| stream | `node.output.delta` | 否，只用于展示 |
| tool | `tool.requested`, `tool.completed` | 是 |
| approval | `approval.requested`, `approval.decided` | 是 |
| artifact | `artifact.created` | 是 |
| usage | `usage.updated` | 否，计量投影 |
| warning | `run.warning` | 否 |

流式 delta 可以限时批量入库，例如 250ms 或 2KB 一条，避免逐 token 写数据库。最终 `node.output.committed` 引用完整 artifact，并明确覆盖临时 delta。

### 7.3 断线恢复

1. 客户端携带 `Last-Event-ID` 重连；
2. API 从 `run_events` 补发 `seq > cursor`；
3. 追平后订阅 Redis `run:{run_id}:events`，收到通知后回查 PostgreSQL；
4. 每 15 秒发送 `: heartbeat`；
5. cursor 太旧或事件已归档时返回 `409 cursor_expired`，客户端重新获取 Run 快照。

SSE 慢消费者设缓冲上限；超过上限主动断开，客户端按游标恢复。

Redis 通知只携带 `run_id` 和最新 `seq`，不携带权威 payload。Pub/Sub 断线不会丢业务事件，因为重连后仍按 `Last-Event-ID` 从 PostgreSQL 补读。

## 8. AgentGraph（LangGraph 实现）

### 8.1 Graph 定义

`AgentGraph` 是领域名称，运行时采用 LangGraph `StateGraph`。Graph 定义是代码中版本化、可测试的静态模板：

```python
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph

builder = StateGraph(SoftwareChangeState)
builder.add_node("validate_input", validate_input)
builder.add_node("retrieve_context", retrieve_context)
builder.add_node("research_agent", research_agent)
builder.add_node("plan_agent", plan_agent)
builder.add_node("plan_verifier", plan_verifier)
builder.add_node("approval_gate", approval_gate)
builder.add_node("coding_agent", coding_agent)
builder.add_node("test_agent", test_agent)
builder.add_node("review_agent", review_agent)
builder.add_node("result_verifier", result_verifier)
builder.add_node("finalize", finalize)
builder.add_edge(START, "validate_input")
# 其余条件边在 versioned graph factory 中声明
graph = builder.compile(checkpointer=postgres_saver)
```

LangGraph 编译之外，项目注册表再校验：

- node key 唯一；
- 起点和终点存在；
- 边目标存在；
- 明确允许的循环边及最大次数；
- 每个节点输入能由上游状态提供；
- terminal 路径完整；
- 子图输入/输出 schema 兼容。

多 Agent 不在运行时任意改图。Planner 输出的是受 schema 限制的 `ExecutionPlan`，Graph 中的 dispatcher 从注册表选择允许的 Agent 节点或子图，并用有界 fan-out 执行。这同时保留多 Agent 动态性和静态可验证性。

Celery 与 LangGraph 边界：

```text
Celery task: run_graph(run_id)
  └─ graph.ainvoke / astream(thread_id=run.langgraph_thread_id)
      ├─ node / conditional edge / subgraph
      ├─ PostgresSaver checkpoint
      └─ interrupt() 等待人工审批
```

Celery 不编排节点，也不使用 chain/chord 表示 AgentGraph。一个 Celery task 可以因为 LangGraph interrupt 正常返回；审批完成后发布新的 `resume_graph` task，并使用 LangGraph `Command(resume=...)` 继续同一 `thread_id`。

### 8.2 默认软件变更图

```text
START
  → validate_input
  → retrieve_context
  → research_agent
  → plan_agent
  → plan_verifier
      ├─ revise_plan ──┐
      └─ approval_gate │
             ↓         │
         coding_agent  │
             ↓         │
          test_agent   │
             ↓         │
         review_agent  │
             ↓         │
       result_verifier │
        ├─ repair_loop ┘
        └─ finalize → END
```

循环次数、Token、工具次数、费用和墙钟时间都受预算限制。

### 8.3 LangGraph Checkpoint

生产环境使用 `AsyncPostgresSaver`。每个 Run 使用稳定且小于 255 字符的 UUID `thread_id`；同一个 Run 的重试和恢复必须复用该 ID。Graph state 只保存继续执行所需的小型数据和 artifact ID，不保存完整代码、测试日志或 secret。

Checkpoint 覆盖：

- graph key/version；
- LangGraph thread/checkpoint namespace；
- 决策所需的最小状态；
- artifact 引用；
- budget 使用量；
- pending approval/tool invocation；
- state schema version。

业务 `runs`/`node_executions`/`run_events` 是面向产品的投影与审计；LangGraph checkpoint 是执行恢复状态。两者职责不同，不复制完整状态。节点成功后先完成业务写入和事件，再让 Graph 进入下一 checkpoint；所有副作用使用 idempotency key。

恢复时：

1. 校验 Graph version 和 checkpoint schema；
2. reconcile 未完成外部调用；
3. 重新获取 workspace lock；
4. 由 LangGraph 从最近 checkpoint 继续；
5. 不重放已确认的非幂等写动作。

## 9. Agent Harness 与 Agent Loop

### 9.1 Harness 接口

```python
@dataclass(frozen=True)
class AgentRequest:
    run_id: UUID
    node_execution_id: UUID
    objective: str
    context_refs: tuple[ArtifactRef, ...]
    allowed_tools: tuple[str, ...]
    output_schema: type[BaseModel]
    budget: AgentBudget


class AgentHarness(Protocol):
    async def execute(self, request: AgentRequest) -> AgentResult: ...
```

Harness 执行顺序：

1. 载入 system policy、Agent profile、任务和检索上下文；
2. 计算剩余预算与工具 capability；
3. 调用 Agent Loop；
4. 所有工具调用先过 Policy Engine；
5. 结构化输出解析、校验和最多两次 repair；
6. Result Verifier 检查证据；
7. 保存 artifact、usage 和事件；
8. 返回可提交结果。

### 9.2 Loop

```text
while not terminal:
  check cancellation and budget
  model_decision = complete(structured_schema)
  if final:
      verify final evidence
      return
  authorize tool request
  execute tool with timeout/idempotency key
  append observation with bounded size
```

不得把模型的自然语言直接解释为 shell 命令或图跳转。模型选择必须落到注册表 ID 和已校验参数。

### 9.3 流式输出和验证

采用双通道：

- Presentation channel：自然语言 delta，可实时展示，标记 `provisional=true`；
- Control channel：完整 JSON/Pydantic 对象，仅在校验和 verifier 通过后驱动状态迁移。

前端看到的思路摘要不是隐式推理过程；只输出面向用户的进度、证据和结论。

## 10. 工具系统与 MCP

### 10.1 工具描述

```python
class ToolSpec(BaseModel):
    name: str
    description: str
    input_schema: dict
    output_schema: dict
    risk: Literal["read", "write", "execute", "network"]
    timeout_seconds: int
    idempotency: Literal["safe", "keyed", "none"]
    approval_policy: str
```

### 10.2 调用流水线

```text
model request
 → schema validation
 → tool registry lookup
 → policy evaluation
 → optional approval
 → capability token issuance
 → adapter/MCP call
 → output size/redaction/schema validation
 → event + artifact
 → observation
```

### 10.3 风险策略

| 操作 | 默认策略 |
|---|---|
| 搜索、读取、符号查询 | 自动允许 |
| 写临时 workspace | 计划审批后允许 |
| 修改用户原仓库 | MVP 禁止 |
| 运行 allowlist 测试命令 | 计划审批后允许 |
| 安装依赖 | 每次显式审批 |
| 外部网络 | 默认拒绝，按域名审批 |
| 删除文件、force push、改凭证 | 拒绝 |

审批绑定规范化后的 `action_hash`，任何参数变化都使旧审批失效。

## 11. Repository、Git 与沙箱

### 11.1 Repository 导入

1. `Path.resolve()`；
2. 验证位于配置的 `REPOFORGE_ALLOWED_REPO_ROOTS`；
3. 验证 `.git` 和工作树状态；
4. 读取 commit、branch 和 remote 元数据；
5. 建立只读登记；
6. 写 Job 开始索引。

### 11.2 工作区

每个写 Run 创建独立 Git worktree：

```text
{workspace_root}/{repository_id}/{run_id}/repo
```

所有路径访问都基于该 root 做 canonical containment check，拒绝符号链接逃逸。Run 完成后默认保留一段可配置时间；清理是独立、可恢复审计的维护任务。

### 11.3 进程执行

- `asyncio.create_subprocess_exec(program, *args)`；
- 禁止字符串 shell 和 `shell=True`；
- command allowlist + 固定 working directory；
- 环境变量 allowlist；
- stdout/stderr 大小和行数上限；
- 进程组超时终止；
- 容器模式设置非 root、CPU、内存、PID、文件和网络限制。

## 12. 索引与检索流水线

### 12.1 索引

```text
scan files
 → ignore policy (.gitignore + project policy)
 → hash and language detect
 → parse with Tree-sitter
 → symbols/references/chunks
 → batch embeddings
 → transactional revision publish
```

新索引先写 staging revision；完成且校验通过后一次性切换 repository 的 active revision。失败不会破坏旧索引。

增量索引按 Git diff 和 content hash 更新。parser、chunker 或 embedding model 变化时生成新 revision，不原地混用。

### 12.2 检索

检索请求包含 query、revision、路径过滤、语言、symbol kind 和 token budget。步骤：

1. query normalization；
2. FTS、vector、symbol 三路并行召回；
3. RRF 融合；
4. 去重和邻接代码扩展；
5. 可选 rerank；
6. context packing，保留来源、行号和 score；
7. 记录 retrieval trace 用于评测。

不得把完整仓库一次性塞入模型上下文。

## 13. 记忆系统

完整的表结构、候选晋升、混合检索、排序、失效和评测方案见 [MEMORY_SYSTEM.md](./MEMORY_SYSTEM.md)。本节只定义后端边界。

记忆类型：

- Working Memory：仅属于当前 Run checkpoint；
- Episodic Memory：一次任务的压缩经验和证据；
- Semantic Memory：经多次验证的仓库事实；
- Procedural Memory：有效策略、工具序列和失败规避规则；
- User Preference：用户明确表达的稳定偏好。

写入流程：

```text
run evidence
 → memory candidate
 → deduplicate / contradiction check
 → confidence and scope validation
 → promote or reject
 → expiry / revalidation
```

模型不能直接写正式记忆。记忆必须记录来源、适用范围、置信度、创建版本、最后验证时间和失效条件。代码事实默认绑定 repository revision；revision 变化后降低权重或重新验证。

“自我进化”只允许受控改进：提出 Prompt/策略/路由候选，在固定评测集和安全测试中与基线对比，通过阈值和人工审批后发布新版本。运行中不得自改生产代码、策略或安全边界。

## 14. Result Verifier

Verifier 输入：任务验收标准、最终声明、Diff、测试、静态检查、审查意见和工具证据。

验证层级：

1. Deterministic checks：测试退出码、文件存在、schema、禁止路径；
2. Policy checks：审批范围、预算、secret 和危险操作；
3. Semantic checks：独立模型按 rubric 审查，但不覆盖确定性失败；
4. Evidence completeness：每项完成声明必须引用 artifact 或 event。

输出：

```json
{
  "verdict": "pass | repair | fail | needs_human",
  "checks": [],
  "missing_evidence": [],
  "repair_instructions": [],
  "confidence": 0.0
}
```

只有 `pass` 能把 Run 转为 `SUCCEEDED`。

## 15. 配置

环境变量只保存环境差异和 secret，业务参数存版本化配置：

```text
REPOFORGE_ENV=development
REPOFORGE_DATABASE_URL=postgresql+psycopg://...
REPOFORGE_REDIS_URL=redis://localhost:6379/0
REPOFORGE_CELERY_BROKER_URL=redis://localhost:6379/1
REPOFORGE_CELERY_RESULT_BACKEND=redis://localhost:6379/2
REPOFORGE_ALLOWED_REPO_ROOTS=D:\code
REPOFORGE_WORKSPACE_ROOT=D:\repoforge-workspaces
REPOFORGE_ARTIFACT_ROOT=D:\repoforge-artifacts
REPOFORGE_MODEL_PROVIDER=...
REPOFORGE_MODEL_API_KEY=...
REPOFORGE_LOG_LEVEL=INFO
REPOFORGE_OTEL_EXPORTER_OTLP_ENDPOINT=...
```

启动时用 Pydantic Settings 校验；缺少必要配置应 fail fast。secret 只能通过 `SecretStr` 使用，日志序列化时统一脱敏。

## 16. 可观测性

每条日志包含：

```text
timestamp, level, service, request_id, trace_id,
owner_id, repository_id, task_id, run_id,
node_execution_id, tool_call_id, event
```

核心指标：

- API latency/error rate；
- Celery queued/started/retried/failed tasks、queue depth 和 worker heartbeat；
- outbox publish latency/failure；
- run 成功率、恢复率和阶段耗时；
- 模型延迟、token、费用、schema repair 次数；
- 工具成功率、审批等待时间；
- 检索 recall proxy 和 context utilization；
- SSE 连接数、补读数、慢消费者断开数。

Trace 从 HTTP 请求传播到 Job、Graph node、model 和 tool。敏感 prompt 内容不作为 span attribute。

## 17. 测试设计

### 17.1 单元测试

- 状态机每条允许/拒绝迁移；
- Graph 编译器；
- Budget、retry、backoff；
- Policy Engine；
- path containment 和命令 allowlist；
- retrieval fusion；
- memory promotion；
- verifier rubric。

### 17.2 集成测试

使用真实 PostgreSQL + pgvector 容器，覆盖：

- migration up/down/up；
- outbox 重复投递不产生重复业务副作用；
- Celery redelivery 后复用 LangGraph checkpoint；
- Run 状态与事件原子性；
- SSE cursor 补读；
- 索引 staging publish；
- advisory lock；
- artifact 权限。

### 17.3 契约测试

- OpenAPI snapshot；
- MCP tools list 和 input/output schema；
- provider model adapter fixture；
- SSE event schema 版本兼容；
- Graph/checkpoint migration。

### 17.4 故障注入

至少验证：模型超时、MCP 断线、Worker kill、数据库短断、重复审批、工具输出过大、磁盘空间不足、取消与完成竞态。

## 18. 实施顺序

1. 配置、日志、数据库、迁移、health；
2. Repository/Task/Run REST 骨架；
3. Redis + Celery + transactional outbox；
4. `run_events` + Redis 通知 + SSE 续传；
5. LangGraph StateGraph、PostgresSaver、state machine、interrupt；
6. Tool Registry、Policy、Approval；
7. Git worktree 和安全进程执行；
8. Tree-sitter 索引与混合检索；
9. Agent Harness、模型 adapter、结构化输出；
10. Coding/Test/Review Agent 与 Result Verifier；
11. 记忆候选、混合检索和评测；
12. 轻量 Memory Graph 与一至二跳检索；
13. 受控自我进化实验闭环。

每一步都必须有可运行的垂直切片，禁止先堆完所有抽象再集成。

## 19. 完成标准

后端 v1.0 完成需满足：

- API 重启不丢任务，Worker 中断后可安全恢复；
- Celery task 重投不会产生重复业务副作用；
- SSE 断开可用 event id 补读；
- 未审批写操作无法执行；
- 所有文件和命令操作通过安全边界；
- Run 成功状态有确定性测试和 verifier 证据；
- 索引版本可复现，搜索结果可追溯到 commit 和行号；
- 模型、工具、Token、费用、审批、Diff、测试都有审计记录；
- 固定评测集可以比较两个 Prompt/Graph 版本并阻止退化发布。

