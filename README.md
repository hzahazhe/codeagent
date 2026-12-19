# RepoForge

**可审计、可恢复、带安全治理的软件工程智能体平台（Software Engineering Agent Platform）**

[![Python](https://img.shields.io/badge/Python-3.12-blue)](https://python.org)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-green)](https://fastapi.tiangolo.com)
[![LangGraph](https://img.shields.io/badge/LangGraph-1.0+-purple)](https://langchain-ai.github.io/langgraph/)
[![React](https://img.shields.io/badge/React-19-blue)](https://react.dev)
[![License](https://img.shields.io/badge/License-MIT-yellow)](LICENSE)

RepoForge 是一个面向本地 Git 代码仓库的软件工程 Agent 平台。导入代码仓库后，可提交**代码问答**或**代码变更（Bug 修复 / 小功能开发）**任务：Agent 自动完成 AST 符号与依赖图索引、四路混合检索与重排、复杂度自适应路由（简单单文件走 Fast Path，中大型改动走完整链路）、调研规划、人工审批、隔离修改（多文件自动触发受控并行 Multi-Agent DAG）、运行测试与自动修复循环（Repair Loop），最终经四层结果验证后交付 Diff 产物。

---

## 🎯 核心能力（已接入主链路）

- **代码感知索引 + AST Code GraphRAG 四路混合检索与重排**：Python `ast` + Tree-sitter 提取符号，SHA-256 增量索引；基于 AST 确定性构建代码依赖图（`IMPORTS` / `CALLS` / `INHERITS`，全部带 `STATIC_EXACT` 文件行号证据）与标签传播社区摘要，与 PostgreSQL FTS（`simple` 分词）、`pgvector` 语义向量、符号表组成**四路并发召回**，经 **Weighted RRF** 融合后由 `CodeAwareReranker`（及可选 `HttpReranker`）二阶段重排。
- **Durable Execution + 复杂度自适应路由 + 受控并行 Multi-Agent DAG**：基于 LangGraph `StateGraph` + `AsyncPostgresSaver` 持久化 Checkpoint，通过 `interrupt()` 挂起审批、`Command(resume=...)` 断点续跑；
  - **零成本任务复杂度路由器（`complexity_router`）**：明确单文件局部改动自动分流至 **Fast Path**（跳过 `research_agent` 与 `plan_agent` 两轮 LLM，直接确定性合成计划并走完整审批与验证闭环），复杂/跨模块需求走完整 **Full Path**；
  - **多文件受控并行执行（`repoforge_core.multiagent`）**：人工批准的计划涉及 `>=2` 个独立文件时，由 `Coordinator` 编译无环 `GraphFragment` 并预留 `BudgetReservation`（含 `synthesis_reserve` 保底），再由 `ParallelDAGExecutor` 按拓扑波次 + 角色级并发信号量（`max_concurrency`）+ 权限单调衰减交集并发执行编码子任务；
  - **计划治理闭环**：内置真·确定性计划校验器（核验 `modify` 文件真实存在、拦截 `.env`/`../` 越权路径）、**Plan Scope Drift 越界守卫**、**有限次动态 Re-plan** 与 **Reflexion 自动修复循环**。
- **分层记忆系统（L1–L4）**：
  - **L1 工作记忆**：LangGraph State + Postgres Checkpoint + `AgentHarness` 上下文窗口自动压缩 + Artifact 外部化；
  - **L2 声明式仓库硬规则（参考 Claude Code / Codex / Antigravity）**：确定性分层加载 `REPOFORGE.md` / `AGENTS.md` / `CLAUDE.md` 及 `.repoforge/rules/*.md`（支持 YAML frontmatter `globs:` 路径按需触发），优先级高于历史经验；
  - **L4 跨任务经验库（PostgreSQL + pgvector）**：强制 `MemoryCandidate → 8 步校验 → Promote` 防投毒，支持 `SUPERSEDED` 版本演化链（高置信度更新替代旧记忆）、按记忆类型区分的半衰期时间衰减（`EPISODIC` 90d / `SEMANTIC` 365d）、召回访问计数回写与结构化根因/踩坑沉淀。
- **纵深安全治理层（Agent Harness & Sandbox）**：
  - `AgentHarness` 统一拦截所有模型/工具调用：接入 `ContextEngine`（九层预算裁剪、XML 闭合标签逃逸防御、`cache_friendly` 静态前缀缓存分离）与 `LoopStrategyRegistry`；内置 Token/工具/时间预算账本、**两阶段上下文窗口自动压缩（阶段 1 压工具正文 + 阶段 2 按原子 `assistant+tool` 轮次归档，严格保持 `tool_call_id` 配对）**、连续 3 轮工具指纹死循环熔断、`KEYED` 幂等键防写操作重复执行、审计事件密钥脱敏；
  - **精准局部代码编辑**：除整文件写入与 `git apply` 外，提供 `workspace.edit_file`（Search-and-Replace + 唯一性校验与多匹配行号定位），避免大模型覆写大文件截断或 unified diff 算错行号；
  - `PolicyEngine` + `ProcessRunner` 纵深防御：禁止修改 `.env` / `.git/config` / `.aws/credentials` 及 `..` 路径逃逸，命令执行强制 `shell=False`、argv 数组、白名单程序与环境变量白名单；
  - **物理工作区隔离**：使用 `git clone --local --no-hardlinks` 为每次 Run 创建独立副本，绝不污染用户原始仓库。
- **多模型 OpenAI 兼容协议适配**：基于 `httpx` 实现 `OpenAICompatibleChatModel` / `OpenAICompatibleEmbeddingModel`，支持 DeepSeek、通义千问（DashScope）、OpenAI、硅基流动、本地 Ollama 与离线 `fake` 模式；内置工具名安全编码映射（`workspace.write_file` ↔ `workspace__write_file`）、畸形参数容错自纠与 429/5xx 指数退避重试。
- **异步解耦、租约自愈与全链路可观测**：FastAPI + Celery 多队列隔离（Worker 自动切 `NullPool` 防跨事件循环崩溃）+ Outbox 补投模式 + **Run 短期租约心跳续租 & 60 秒僵死任务自动回收（`runs/lease.py` + Beat `recover_stale_runs`）** + SSE 断线补读（`Last-Event-ID` + 短事务查询防占满连接池）+ `GET /api/v1/runs/{run_id}/trace` 事件溯源 Trace 聚合接口 + `GET /api/v1/agents/graphs` 静态图蓝图导出。
- **双模生产级 MCP 集成（Server + Client + Bridge）**：`apps/repository_mcp` 支持 `stdio` 与 `Streamable HTTP`（`POST /mcp` + `GET /health`）双传输模式，暴露 6 个受控工具与 `resources/list` + `resources/read` 协议，强制接入 `PolicyEngine` 拦截 `.env`/密钥文件；`repoforge_core.mcp` 实现真实双模 `MCPClientManager`、ANSI/Bidi 纵深描述清洗、`CAPABILITY_DRIFT` 漂移熔断与 `MCPToolBridge`，并通过 `REPOFORGE_MCP_SERVERS_JSON` 无缝接入 Worker / LangGraph / `AgentHarness` 主链路。
- **受控自我进化闭环（对标 `/learn` + Eval-Driven Gate）**：从 `run_events` 自动抽取进化信号 → `FailureMiner` 挖掘失败模式并自动生成改进假设 → **不可变安全红线硬校验**（一票否决越权变更）→ 真实 `benchmark_repo` 评测门禁对比 → 人工审批后物化为可 Git Review 的 L2 规则文件（`.repoforge/rules/learned-*.md`），支持秒级回滚（`.disabled`）。
- **自动化评测与消融实验**：内置 `benchmark_repo` 靶场与 30 条评测用例，支持离线检索消融实验（Recall@K / MRR）、跨模块多跳影响面评测、受控自我进化闭环演示（`--mode evolve`）、离线冒烟测试和真实 LLM 端到端评测。

> **模块范围说明**：`packages/repoforge_core` 中全部核心子系统——四路检索与 AST Code GraphRAG、L1–L4 分层记忆、`contexts/`（九层防注入上下文引擎 + `cache_friendly` 前缀缓存分离）、`agents/loop.py`（策略注册表与七阶段观测）、`runs/lease.py`（租约心跳与僵死任务自愈）、`graphs/definitions.py`（静态图蓝图 API）、计划治理、受控自我进化、双模 MCP、`documents.split_markdown` 与 `multiagent/` 并行 DAG 执行器——**均已接入生产主链路**并配有完整测试覆盖。

---

## 🏗️ 系统架构

```text
浏览器 (React 19 SPA)
  │  REST / SSE (Last-Event-ID 断线补读)
  ▼
FastAPI API (apps/api)
  ├──► PostgreSQL + pgvector (事实源 / 符号索引 / 向量 / Checkpoint / Outbox)
  ├──► Redis (Celery Broker / 事件通知)
  └──► Celery Worker (apps/worker)
         ├──► 隔离工作区 (git clone --local --no-hardlinks)
         └──► LangGraph Workflow (13 节点注册: complexity_router 分流 Fast Path / Full Path + interrupt 审批门 + Repair Loop)
                ├── multiagent/ (Coordinator + ParallelDAGExecutor: 拓扑波次并发 / 权限单调衰减 / 层级预算预留)
                ├── HybridRetrievalEngine (FTS + Vector + Symbol + AST Code GraphRAG → Weighted RRF + Reranker)
                ├── Layered Memory (L1 Checkpoint + L2 REPOFORGE.md/rules + L4 pgvector 经验库)
                ├── AgentHarness (预算账本 / 上下文自动压缩 / 死循环熔断 / 幂等键 / PolicyEngine)
                ├── OpenAICompatibleChatModel (工具名映射 / 容错 / 重试)
                ├── Dual-Transport MCP (stdio + Streamable HTTP /mcp + MCPToolBridge)
                └── WorkspaceToolExecutor + ProcessRunner (edit_file / shell=False / 白名单)
```

---

## 🚀 快速启动

### 前置要求

- Python 3.12+ · Node.js 22.12+ · Docker · uv · pnpm

### 1. 配置模型（支持真实 LLM 或离线 `fake` 模式）

复制 `.env.example` 为 `.env`：

```bash
# 示例 A：DeepSeek（推荐，性价比高）
REPOFORGE_MODEL_PROVIDER=deepseek
REPOFORGE_MODEL_NAME=deepseek-chat
REPOFORGE_MODEL_API_KEY=sk-your-deepseek-key

# 示例 B：通义千问 DashScope（Chat + Embedding 一体）
REPOFORGE_MODEL_PROVIDER=qwen
REPOFORGE_MODEL_NAME=qwen-plus
REPOFORGE_MODEL_API_KEY=sk-your-dashscope-key
REPOFORGE_EMBEDDING_MODEL=text-embedding-v3

# 示例 C：本地 Ollama（免 API Key）
REPOFORGE_MODEL_PROVIDER=ollama
REPOFORGE_MODEL_NAME=qwen2.5-coder:7b
REPOFORGE_EMBEDDING_MODEL=nomic-embed-text
```

### 2. 启动基础设施与服务

```bash
# 1. 启动 PostgreSQL (pgvector) 和 Redis
docker compose up -d postgres redis

# 2. 安装依赖并执行数据库迁移
uv sync --all-groups
uv run alembic upgrade head

# 3. 启动服务（四个终端，或直接使用 docker compose up -d）
uv run uvicorn repoforge_api.main:app --reload --port 8000
uv run celery -A repoforge_worker.celery_app worker --loglevel=INFO --queues=agent_runs,indexing,evaluations,maintenance
uv run celery -A repoforge_worker.celery_app beat --loglevel=INFO
pnpm --filter web dev
```

访问 `http://localhost:5173`。

---

## 📊 评测与检索消融实验（开箱可跑）

```bash
# 1. 离线代码检索消融实验（对比 Lexical / Symbol / Hybrid RRF 的 Recall@K 与 MRR）
uv run python scripts/run_benchmark.py --mode retrieval

# 2. 离线端到端冒烟评测（真实 Git 隔离工作区 + 真实 pytest + 4 类安全拦截 + Repair Loop 自动修复）
uv run python scripts/run_benchmark.py --mode smoke

# 3. 受控自我进化闭环演示（事件抽取 -> 失败挖掘 -> 安全红线拦截 -> 检索门禁 -> /learn 落盘与回滚）
uv run python scripts/run_benchmark.py --mode evolve

# 4. 接入真实大模型实跑 benchmark_repo 并生成评测报告
REPOFORGE_MODEL_PROVIDER=deepseek \
REPOFORGE_MODEL_NAME=deepseek-chat \
REPOFORGE_MODEL_API_KEY=sk-xxx \
uv run python scripts/run_benchmark.py --mode live --output docs/BENCHMARK_REPORT.md
```

---

## 🧪 测试

```bash
# 后端全量测试（单元 + 集成，当前 297 passed）
uv run pytest tests/ -v

# 前端测试（当前 16 passed）/ 类型检查 / 构建
pnpm --filter web test --run
pnpm --filter web typecheck && pnpm --filter web build
```

---

## 📚 文档导航

| 文档 | 说明 |
| --- | --- |
| [**校招面试指南**](./docs/INTERVIEW_GUIDE.md) | 简历 STAR 模板、3 分钟讲解、高频深挖问题与演示剧本 |
| [快速启动](./docs/QUICKSTART.md) | 本地开发环境启动步骤 |
| [架构概览](./docs/ARCHITECTURE.md) | 系统分层与模块边界 |
| [初学者指南](./docs/BEGINNER_GUIDE.md) | 从零理解项目核心链路 |
| [后端设计](./docs/docs/BACKEND_DESIGN.md) | API / 数据库 / LangGraph 详细设计 |
| [前端设计](./docs/docs/FRONTEND_DESIGN.md) | React SPA / SSE 状态同步设计 |

---

## 🔌 MCP Server（stdio + Streamable HTTP 双模式）

`apps/repository_mcp` 同时支持 `stdio`（供 Claude Desktop / Cursor / 本地子进程调用）与 `Streamable HTTP`（供 Docker Compose 与远程 Agent 调用），暴露 6 个受控工具（`search_code` / `get_symbol` / `read_file` / `list_files` / `get_diff` / `run_tests`）及 `resources/list` + `resources/read` 协议，统一经 `PolicyEngine` 拦截 `.env` / 密钥文件并复用 `repoforge_core.tools.builtin` 沙箱执行器。

```bash
# 1. 本地 stdio 模式（默认）
REPOFORGE_MCP_ROOT=/path/to/your/repo uv run python -m repoforge_repository_mcp.server

# 2. 全局只读熔断模式（禁用 run_tests）
REPOFORGE_MCP_READ_ONLY=1 REPOFORGE_MCP_ROOT=/path/to/repo uv run python -m repoforge_repository_mcp.server

# 3. Streamable HTTP 模式（监听 /mcp 与 /health，Docker Compose 默认采用）
REPOFORGE_MCP_TRANSPORT=http REPOFORGE_MCP_ROOT=/path/to/repo uv run python -m repoforge_repository_mcp.server
```

## 🤝 License

MIT
