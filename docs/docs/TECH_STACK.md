# RepoForge 技术选型与工程约束

> 文档状态：Implementation Baseline v1.0  
> 更新日期：2026-10-26  
> 适用范围：RepoForge MVP 到 v1.0  
> 上位文档：[项目设计](../REPOFORGE_PROJECT_DESIGN.md) · [通用 Agent 框架](../AGENT_FRAMEWORK_DESIGN.md)
> 架构决策：[ADR-0001：采用 LangGraph、Celery 与 Redis](./adr/0001-mainstream-runtime-stack.md)

---

## 1. 选型结论

RepoForge 采用“模块化单体 API + Celery Worker + Redis Broker + LangGraph Agent 工作流 + PostgreSQL 持久化 + React 单页应用”的主流架构。

选型优先考虑招聘市场可识别度、官方生态、社区资料和工程复用价值。项目不重复实现通用任务队列和图执行框架；自研部分集中在 Agent Harness、安全策略、上下文工程、代码检索、结果验证、记忆治理和评测。

```text
Browser ──HTTP/SSE──► React SPA ──► FastAPI API
                                      ├──► PostgreSQL + pgvector
                                      ├──► Redis cache / PubSub
                                      └──► Celery task ──► Redis broker
                                                           │
                                                           ▼
                                                     Celery Worker
                                                           │
                                           LangGraph + Postgres checkpointer
                                                           │
                                      ┌────────────────────┼──────────────┐
                                      ▼                    ▼              ▼
                                   LLM API          Repository MCP    Sandbox/Git
```

## 2. 运行时基线

| 领域 | 选择 | 项目基线 | 用途 |
|---|---|---:|---|
| Python | CPython | 3.12 | API、Worker、Agent 运行时 |
| Python 包管理 | uv | 锁定到仓库 lockfile | 虚拟环境、依赖锁定、命令执行 |
| Web API | FastAPI | 兼容 Python 3.12 的稳定版本 | REST、OpenAPI、SSE 鉴权入口 |
| ASGI Server | Uvicorn | 与 FastAPI 联合锁定 | 本地和容器服务 |
| 数据校验 | Pydantic 2 | 2.x | API DTO、配置、工具输入输出 |
| ORM | SQLAlchemy | 2.x async | 数据访问、事务与映射 |
| PostgreSQL Driver | psycopg | 3.x async | 异步数据库连接 |
| 迁移 | Alembic | 1.x | 数据库版本管理 |
| 数据库 | PostgreSQL | 17 | 业务数据、事件、Graph checkpoint、全文检索 |
| 向量扩展 | pgvector | 0.8.x 或经测试的更新小版本 | 代码块和记忆向量检索 |
| 缓存与消息中间件 | Redis | 7.4+ 或经测试稳定版 | Celery broker、短缓存、限流、事件唤醒 |
| 后台任务 | Celery | 5.6.x 稳定系列 | 索引、Agent Run、评测和维护任务 |
| Worker 监控 | Flower | 与 Celery 兼容版本 | 开发和运维查看任务/Worker |
| Agent 工作流 | LangGraph | 1.x 稳定系列 | 图编排、Checkpoint、Interrupt、子图 |
| Agent/模型抽象 | LangChain Core | 1.x 稳定系列 | Message、模型、工具与结构化输出适配 |
| Graph Checkpoint | langgraph-checkpoint-postgres | 与 LangGraph 联合锁定 | 生产持久化和恢复 |
| MCP | 官方 Python SDK | lockfile 固定 | MCP Client/Server 和 Streamable HTTP |
| HTTP Client | httpx | 0.28.x 或经测试版本 | 模型、MCP 和外部 HTTP 调用 |
| 代码解析 | Tree-sitter Python bindings | lockfile 固定 | 符号、引用和代码块提取 |
| 日志 | structlog | lockfile 固定 | JSON 结构化日志 |
| 可观测性 | OpenTelemetry | lockfile 固定 | Trace、Metric、上下文传播 |
| Node.js | Node.js | 22.12+ | 前端构建和测试 |
| JS 包管理 | pnpm | 10.x，Corepack 固定 | workspace 与依赖锁定 |
| UI 框架 | React | 19.x | 前端视图 |
| 语言 | TypeScript | 5.x strict | 前端类型安全 |
| 构建工具 | Vite | 当前兼容稳定版 | 开发服务器、构建、代理 |
| 路由 | React Router | 7.x | 页面路由与 URL 状态 |
| 服务端状态 | TanStack Query | 5.x | 请求、缓存、失效和重试 |
| 客户端瞬时状态 | Zustand | 5.x | 流式事件、面板和选择状态 |
| 图可视化 | @xyflow/react | 12.x | AgentGraph 节点与边 |
| 代码编辑/差异 | @monaco-editor/react | lockfile 固定 | 代码浏览和 Diff 审批 |
| 运行时校验 | Zod | 4.x | SSE、配置和边界数据校验 |
| 图表 | Recharts | 3.x | 评测、耗时和 Token 图表 |
| 样式 | Tailwind CSS | 4.x | Design token 和布局 |
| 单元测试 | pytest / Vitest | lockfile 固定 | 后端/前端单测 |
| UI 测试 | Testing Library + MSW | lockfile 固定 | 组件和 API Mock |
| E2E | Playwright | lockfile 固定 | 浏览器主流程测试 |

版本表表达兼容系列，不表示自动升级。合并到主分支的实际版本必须同时记录在 `uv.lock`、`pnpm-lock.yaml` 和容器镜像标签中。

## 3. 后端选型

### 3.1 FastAPI + Pydantic 2

选择原因：

- 原生 ASGI 和异步 I/O，适合 SSE、模型调用和并发工具调用；
- 基于类型声明生成 OpenAPI，可直接生成前端 TypeScript 类型；
- Pydantic 同时覆盖配置、接口 DTO、工具参数和结构化模型输出；
- 学习成本和作品展示价值优于自建 HTTP 层。

约束：

- 路由仅处理协议转换、身份上下文和应用服务调用；
- 不在路由内编写 AgentGraph、SQL 或 Git 操作；
- 输入 DTO、输出 DTO、领域模型分离；
- 任何来自模型或 MCP 的数据都视为不可信输入，必须校验。

### 3.2 SQLAlchemy async + psycopg 3

所有在线路径使用异步引擎。一个 HTTP 请求、一个后台 Job 执行尝试各持有自己的 `AsyncSession`，禁止在并发 task 之间共享 Session。

统一采用 Unit of Work：

```text
Application Service
  └─ UnitOfWork
      ├─ repositories
      ├─ append domain events
      └─ commit / rollback
```

长时间 LLM、MCP 或测试调用不得持有数据库事务。流程是“读取并提交状态 → 外部调用 → 新事务写回结果”。

### 3.3 PostgreSQL 承担持久化事实

1. 业务数据：仓库、任务、运行、审批、工具调用；
2. Event Store：追加式 `run_events` 支撑审计和 SSE 补读；
3. LangGraph Postgres checkpointer：图状态、人工中断和故障恢复；
4. 检索：PostgreSQL 全文检索 + pgvector 混合召回。

PostgreSQL 是业务状态和 Agent 状态的持久化事实源。Celery 状态和 Redis key 只用于调度与加速，不作为 UI 判断 Run 成败的权威数据。

### 3.4 Celery + Redis 后台任务

Celery Worker 执行：

- 仓库索引；
- LangGraph run；
- 模型与工具调用；
- 测试与验证；
- 记忆提取、压缩和离线评测。

Redis 作为 Celery broker，任务使用 JSON 序列化、显式队列、超时、有限重试和指数退避。长任务启用 late acknowledgement 的前提是入口幂等；业务副作用仍由数据库幂等键和 LangGraph checkpoint 防重。Celery result backend 只保留短期运维信息，产品状态读取 PostgreSQL。

职责边界：Celery 只调度“运行一次 Graph/索引/评测”这类粗粒度任务，不使用 Celery Canvas 编排 Agent 节点；节点、条件边、循环、子图和 human-in-the-loop 全部由 LangGraph 负责。

### 3.5 Redis 的边界

Redis 用于：

- Celery broker；
- 短 TTL 查询缓存和分布式限流；
- `run:{id}:events` Pub/Sub 通知在线 SSE 实例；
- 短期幂等/防抖辅助键。

Redis Pub/Sub 是瞬时通知，不可重放。SSE 客户端断线后的事件补读仍查询 PostgreSQL `run_events`。MVP 不使用 Redis 保存正式记忆、Graph checkpoint 或最终任务状态。

## 4. 前端选型

### 4.1 React + TypeScript + Vite

RepoForge 是高交互控制台而非内容型网站，不需要 SSR/SEO，因此使用 Vite SPA，避免 Next.js 的服务端渲染与路由复杂度。

TypeScript 必须开启：

```json
{
  "compilerOptions": {
    "strict": true,
    "noUncheckedIndexedAccess": true,
    "exactOptionalPropertyTypes": true,
    "useUnknownInCatchVariables": true
  }
}
```

### 4.2 状态分工

| 状态类型 | 所有者 | 示例 |
|---|---|---|
| 服务端实体 | TanStack Query | Repository、Run、Approval、Eval |
| 流式临时状态 | Zustand | 当前 run 的增量 token、连接状态、临时事件缓冲 |
| 可分享页面状态 | URL | tab、过滤器、选中节点、事件游标 |
| 表单状态 | React Hook Form + Zod | 创建任务、审批表单 |
| 组件局部状态 | React | 弹窗、hover、折叠状态 |

同一个服务端实体不能同时复制到 Query cache 和全局 Zustand。SSE 事件先进入 reducer，稳定实体通过 `queryClient.setQueryData` 或 invalidate 更新。

### 4.3 React Flow + Monaco

React Flow 展示 Graph 定义和 Run 实例，不允许前端自行判断业务状态。节点状态由后端事件投影产生。

Monaco 用于：

- 只读代码预览；
- 原文件/修改文件 Diff；
- 审批前的逐文件审查；
- 定位测试错误行。

MVP 不做浏览器内完整 IDE、语言服务器和任意终端。

## 5. Agent 与代码智能技术

### 5.1 模型适配层

业务层依赖自定义接口，不直接依赖某一家 SDK：

```python
class ChatModel(Protocol):
    async def complete(self, request: ModelRequest) -> ModelResponse: ...
    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelDelta]: ...


class EmbeddingModel(Protocol):
    async def embed(self, texts: list[str]) -> list[list[float]]: ...
```

结构化决策通过 Pydantic schema 校验。展示文本可流式输出；会驱动状态迁移、工具调用或写文件的决策必须等完整结构化结果校验通过后提交。

### 5.2 Agent Harness

Agent Harness 是 Agent 执行的统一边界，负责：

- Prompt 和上下文装配；
- 模型、工具、预算和取消信号；
- 事件记录；
- 超时、重试和幂等键；
- 结构化输出校验；
- Result Verifier；
- 敏感信息脱敏。

Agent Harness 是项目自己的治理层；底层模型与工具类型优先复用 LangChain Core。Agent Loop 是 LangGraph 中的一个 Agent 节点或预构建 Agent；LangGraph 负责多个步骤、Interrupt 和多个 Agent 的持久化编排。三者不是替代关系。

项目文档中的 `AgentGraph` 是领域名称，实现统一落到 LangGraph：

```text
AgentGraph（领域设计）
  └─ LangGraph StateGraph（技术实现）
      ├─ PostgresSaver checkpoint
      ├─ interrupt / Command resume
      ├─ subgraph / parallel branches
      └─ stream events
```

不再自研通用 Graph compiler、checkpoint engine 或调度器，只增加 RepoForge 所需的静态注册、状态 schema、策略校验和事件投影。

### 5.3 Tree-sitter 与检索

Tree-sitter 只构建“代码导航索引”：文件、符号、定义、引用、调用边和代码块。它不是通用知识图谱。

检索采用三路召回：

```text
query
  ├─ lexical: PostgreSQL FTS
  ├─ semantic: pgvector
  └─ structural: symbol/reference edges
         ↓
      RRF/加权融合
         ↓
     rerank + context packing
```

这避免了“使用代码符号图”与“不构建复杂知识图谱”的冲突。

## 6. MCP 与工具协议

MCP 用于外部能力接入；内部核心服务仍使用普通 Python 接口，避免所有调用都绕 MCP。MCP Server 和低层 Client 优先采用官方 Python SDK。LangChain MCPAdapter 当前标记为 beta，因此只能封装在 adapter 后面，不能让业务层直接依赖其不稳定 API。

首个 MCP Server 为 `repository_mcp`：

- `search_code`
- `get_symbol`
- `read_file`
- `list_files`
- `get_diff`
- `run_tests`

写工具必须经 Policy Engine 和 Approval Gate。工具契约包含 JSON Schema、风险等级、超时、幂等策略、可取消性和审计字段。

## 7. 暂不选用的技术及升级触发条件

| 暂不采用 | 原因 | 何时重新评估 |
|---|---|---|
| Kafka | 事件规模与团队规模不足 | 需要多消费者长期重放和独立数据平台 |
| Neo4j | MVP 的代码边和轻量记忆关系图由 PostgreSQL 关系表承载 | 百万级边、深层遍历或图算法成为核心功能 |
| Temporal | LangGraph + Celery 已覆盖 Agent 工作流与后台任务 | 非 Agent 的跨服务长事务和补偿流程显著增长 |
| Kubernetes | 本地/单机 Compose 足够 | 多节点、自动扩缩容和正式 SRE 要求 |
| Next.js | 不需要 SSR/SEO | 产品出现公开内容站或服务端 UI 聚合 |
| WebSocket | 服务端主要单向推送，SSE 更简单 | 需要高频双向协同编辑 |

## 8. 仓库与依赖边界

建议 monorepo：

```text
repoforge/
├─ apps/
│  ├─ api/                 # FastAPI 进程入口
│  ├─ worker/              # Celery app、tasks 与 worker 入口
│  ├─ repository_mcp/      # MCP server
│  └─ web/                 # React SPA
├─ packages/
│  └─ repoforge_core/      # 后端模块化单体代码
├─ migrations/
├─ tests/
│  ├─ unit/
│  ├─ integration/
│  ├─ contract/
│  └─ e2e/
├─ deploy/
│  ├─ compose.yaml
│  └─ docker/
├─ docs/
├─ pyproject.toml
├─ uv.lock
├─ pnpm-workspace.yaml
└─ pnpm-lock.yaml
```

依赖方向：

```text
domain <- application <- adapters <- process entrypoints
```

- `domain` 不导入 FastAPI、SQLAlchemy、模型 SDK、MCP SDK；
- `application` 只依赖端口 Protocol；
- `adapters` 实现数据库、LangChain/LangGraph、Celery、Redis、MCP、Git、沙箱；
- `apps/*` 负责装配依赖和启动生命周期。

## 9. 安全默认值

- 本地单用户模式也生成 owner identity，所有资源查询带 owner 条件；
- Git 和进程工具只接受参数数组，禁止 `shell=True`；
- 仓库路径经 `resolve()` 后必须位于批准的 workspace root；
- 环境变量按 allowlist 注入沙箱；
- API、日志、事件、模型上下文统一做 secret redaction；
- Diff 写入前扫描凭证模式和超大/二进制文件；
- MCP server 按 capability 单独授权，默认无写权限；
- 浏览器不保存模型 API Key；服务端 secret 不进入事件 payload；
- 前端把仓库内容、模型输出和工具输出都当成不可信文本渲染。

## 10. 质量门槛

后端每次合并必须通过：

```powershell
uv run ruff check .
uv run ruff format --check .
uv run mypy packages apps
uv run pytest tests/unit tests/integration tests/contract
```

前端每次合并必须通过：

```powershell
pnpm --filter web lint
pnpm --filter web typecheck
pnpm --filter web test
pnpm --filter web build
```

主流程发布前必须通过 Playwright E2E 和固定评测集。覆盖率是辅助信号；核心状态机、策略引擎、恢复路径、审批和路径安全必须有明确测试。

## 11. 版本升级策略

1. 自动化只提交升级 PR，不直接合并；
2. Patch 版本通过全部 CI 后可合并；
3. Minor/Major 版本先阅读迁移指南，并运行契约测试与 E2E；
4. PostgreSQL、pgvector、Tree-sitter grammar 和模型版本必须运行索引回归；
5. 模型别名不能作为评测基线，评测记录实际 model snapshot；
6. 每个发布 tag 保存 lockfile、迁移版本、Prompt 版本、Graph 版本和评测报告。

## 12. 官方资料

- FastAPI async：https://fastapi.tiangolo.com/async/
- SQLAlchemy asyncio：https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html
- PostgreSQL LISTEN：https://www.postgresql.org/docs/current/sql-listen.html
- pgvector：https://github.com/pgvector/pgvector
- React versions：https://react.dev/versions
- React + TypeScript：https://react.dev/learn/typescript
- Vite guide：https://vite.dev/guide/
- React Flow：https://reactflow.dev/learn
- TanStack Query：https://tanstack.com/query/latest
- Celery tasks：https://docs.celeryq.dev/en/stable/userguide/tasks.html
- Celery Redis broker：https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/redis.html
- Redis Pub/Sub：https://redis.io/docs/latest/develop/use-cases/pub-sub/
- LangGraph persistence：https://docs.langchain.com/oss/python/langgraph/persistence
- LangChain multi-agent：https://docs.langchain.com/oss/python/langchain/multi-agent
- LangChain MCP：https://docs.langchain.com/oss/python/langchain/mcp

