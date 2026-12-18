# RepoForge 开发实施指南

> 文档状态：Implementation Baseline v1.0  
> 更新日期：2026-10-26  
> 面向对象：个人开发者 / 求职作品集开发  
> 配套文档：[技术选型](./TECH_STACK.md) · [后端设计](./BACKEND_DESIGN.md) · [前端设计](./FRONTEND_DESIGN.md) · [记忆系统](./MEMORY_SYSTEM.md)

---

## 1. 如何使用这组文档

开发时按以下优先级处理冲突：

1. 安全、数据完整性和用户明确要求；
2. `../REPOFORGE_PROJECT_DESIGN.md` 的产品范围与验收标准；
3. 本目录的前后端和技术基线；
4. `../AGENT_FRAMEWORK_DESIGN.md` 的通用扩展设计；
5. 具体实现便利性。

任何跨模块行为变化先写 ADR；任何 API/SSE/MCP 契约变化先更新 schema 和测试；任何数据库变化必须通过 Alembic。

## 2. MVP 交付定义

MVP 只需要跑通三条高质量闭环：

### 2.1 代码问答

```text
导入仓库 → 索引 → 输入问题 → 混合检索 → Research Agent
→ 带文件/符号/行号回答 → 查看检索证据
```

### 2.2 Bug 修复

```text
提交 Bug → 分析/计划 → 人工批准 → 独立 worktree 修改
→ 运行测试 → Review → Result Verifier → Diff 和证据
```

### 2.3 运行恢复

```text
执行中的 Run → kill Celery Worker → broker 重投任务 → 新 Worker 消费
→ LangGraph Postgres checkpoint 恢复 → 不重复写操作 → Run 完成
```

这三条全部可靠后，再开发记忆、自我进化和更复杂多 Agent 能力。

## 3. 本地环境

### 3.1 前置软件

- Git 2.45+
- Python 3.12
- uv
- Node.js 22.12+
- Corepack + pnpm 10.x
- Docker Desktop / Docker Engine + Compose v2（运行 PostgreSQL、Redis）
- 一个支持的模型 API 凭证，或项目内 fake model

Windows 开发统一使用 PowerShell 7。路径处理必须用 `pathlib`，不要在业务代码拼接斜杠。多版本管理建议使用 `pyenv`（Python）和 `nvm-windows` 或 `fnm`（Node.js）。

### 3.2 初始化目标目录

```text
repoforge/
├─ apps/api/src/repoforge_api/
├─ apps/worker/src/repoforge_worker/
├─ apps/repository_mcp/src/repoforge_repository_mcp/
├─ apps/web/
├─ packages/repoforge_core/src/repoforge_core/
├─ migrations/versions/
├─ tests/{unit,integration,contract,e2e}/
├─ deploy/docker/
├─ docs/adr/
├─ scripts/
├─ pyproject.toml
├─ compose.yaml
├─ pnpm-workspace.yaml
└─ .env.example
```

不要在根目录堆业务模块。API、Worker 和 MCP 是薄入口，核心逻辑放 `repoforge_core`。

## 4. 配置文件

### 4.1 `.env.example`

仓库只提交示例，不提交真实密钥：

```dotenv
REPOFORGE_ENV=development
REPOFORGE_API_HOST=127.0.0.1
REPOFORGE_API_PORT=8000
REPOFORGE_DATABASE_URL=postgresql+psycopg://repoforge:repoforge@127.0.0.1:5432/repoforge
REPOFORGE_REDIS_URL=redis://127.0.0.1:6379/0
REPOFORGE_CELERY_BROKER_URL=redis://127.0.0.1:6379/1
REPOFORGE_CELERY_RESULT_BACKEND=redis://127.0.0.1:6379/2
REPOFORGE_ALLOWED_REPO_ROOTS=D:\code
REPOFORGE_WORKSPACE_ROOT=D:\repoforge-data\workspaces
REPOFORGE_ARTIFACT_ROOT=D:\repoforge-data\artifacts
REPOFORGE_MODEL_PROVIDER=fake
REPOFORGE_MODEL_NAME=fake-deterministic-v1
REPOFORGE_MODEL_API_KEY=
REPOFORGE_EMBEDDING_MODEL=fake-embedding-v1
REPOFORGE_WORKER_CONCURRENCY=2
REPOFORGE_REPOSITORY_MCP_HOST=127.0.0.1
REPOFORGE_REPOSITORY_MCP_PORT=5100
REPOFORGE_LOG_LEVEL=INFO
REPOFORGE_WEB_ORIGIN=http://localhost:5173
```

`.gitignore` 至少包含 `.env`、`.venv`、`node_modules`、Playwright 输出、coverage、运行 workspace 和 artifact 数据。

### 4.2 配置分层

```text
code defaults < versioned environment config < environment variables
```

安全策略的下限不能被普通环境变量关闭。例如生产环境不得用 `ALLOW_ALL_TOOLS=true` 绕过 Policy Engine。

## 5. 推荐开发命令

在项目真正初始化后，根目录统一提供以下命令。README 不应要求开发者记忆底层长命令。

### 5.1 基础设施

```powershell
docker compose up -d postgres redis
docker compose ps
docker compose logs -f postgres
```

### 5.2 后端

```powershell
uv sync --all-groups
uv run alembic upgrade head
uv run uvicorn repoforge_api.main:app --reload --port 8000
uv run celery -A repoforge_worker.celery_app worker --loglevel=INFO --queues=agent_runs,indexing,evaluations,maintenance
uv run celery -A repoforge_worker.celery_app beat --loglevel=INFO
uv run celery -A repoforge_worker.celery_app flower --port=5555
uv run python -m repoforge_repository_mcp
```

### 5.3 前端

```powershell
corepack enable
pnpm install --frozen-lockfile
pnpm --filter web dev
```

Vite 开发代理将 `/api` 转发到 `http://127.0.0.1:8000`，保证浏览器 REST 和 SSE 同源。

### 5.4 一键开发

后续可提供 `scripts/dev.ps1` 分别启动 infra、API、Worker 和 Web，但脚本需要：

- 检查端口和依赖；
- 每个进程独立可见日志；
- Ctrl+C 能清理子进程；
- 不自动安装未知系统软件；
- 不吞掉启动失败。

## 6. 首次初始化步骤

### Phase 0：仓库脚手架

1. 创建 `pyproject.toml`、workspace package 和前端 Vite 项目；
2. 配置 Ruff、mypy、pytest、ESLint、TypeScript、Vitest；
3. 加入 `.editorconfig`、`.gitattributes`、`.gitignore`；
4. 创建 Compose PostgreSQL + pgvector、Redis；
5. 建立 CI 空流水线；
6. 添加 `make` 等价的 PowerShell/npm 统一命令；
7. 提交第一份 ADR：模块化单体 + Worker。

验收：新机器按 README 可启动数据库、后端 health 和前端空壳。

### Phase 1：可靠执行底座

1. Settings、日志、request id、错误模型；
2. SQLAlchemy async engine 和 UoW；
3. Alembic 初始迁移；
4. Repository、Task、Run 最小实体；
5. Redis + Celery 显式队列；
6. Transactional outbox 和幂等 task 入口；
7. `run_events`、Redis 唤醒和 SSE；
8. fake task 验证 retry/redelivery。

验收：启动一个 30 秒 fake task，中途杀 Worker，消息安全重投且同一业务副作用只提交一次。

### Phase 2：Graph 与工具安全

1. LangGraph `StateGraph`、graph factory、registry；
2. `AsyncPostgresSaver`、NodeExecution、budget；
3. ToolSpec、registry、adapter；
4. Policy Engine 和 Approval；
5. workspace/Git service；
6. safe subprocess；
7. Graph 可视化 API。

验收：静态 Demo Graph 能通过 `interrupt` 暂停请求审批，批准后用 `Command(resume=...)` 继续并写临时 worktree，拒绝后安全结束；Worker 重启后从 PostgreSQL checkpoint 恢复。

### Phase 3：代码理解

1. 文件扫描和 ignore policy；
2. Tree-sitter Python parser；
3. symbol/reference/chunk；
4. embedding adapter 和 pgvector；
5. FTS + vector + structural fusion；
6. retrieval trace；
7. 仓库、文件、符号和搜索前端。

验收：对固定 Python 仓库的 20 个问题计算 Recall@K，并能从 UI 跳到正确文件行。

### Phase 4：Agent 闭环

1. Model adapter + fake/recorded model；
2. Prompt registry/version；
3. Agent Harness 和 Loop；
4. Research/Plan/Coding/Test/Review Agent；
5. structured output repair；
6. Result Verifier；
7. Run Timeline、Graph、Diff、Approval UI。

验收：固定的三个 Bug case 至少两个一次闭环通过，第三个能正确失败并说明证据，而不是虚假成功。

### Phase 5：记忆、评测与受控进化

1. memory candidate 和 promotion；
2. 记忆检索、冲突和过期；
3. evaluation suite/case/run；
4. Prompt/Graph A/B runner；
5. regression gate；
6. 人工批准版本发布；
7. Memory/Evaluation UI。

验收：候选 Prompt 在固定评测集上对比基线；如果安全或成功率退化，系统禁止晋升。

## 7. 每日开发循环

```text
选一个垂直 ticket
 → 明确 acceptance criteria
 → 先写失败测试/契约
 → 最小实现
 → 本地 lint/type/test
 → 手工走一次用户路径
 → 更新文档/ADR
 → 小提交
```

一个 ticket 最好 0.5–2 天。超过 3 天应拆为 schema、application、adapter、UI 或测试子任务。

## 8. 后端新增功能流程

以“新增暂停 Run”为例：

1. 在领域层定义合法迁移和错误；
2. application command 定义输入和权限；
3. repository port 增加所需原子操作；
4. SQLAlchemy adapter 实现并加集成测试；
5. 同事务写状态和 event；
6. FastAPI route 转换 HTTP DTO；
7. 更新 OpenAPI snapshot；
8. 前端生成类型并实现 mutation；
9. 加竞争条件测试，如 pause/cancel 同时到达；
10. 更新文档。

路由示意：

```python
@router.post("/runs/{run_id}/cancel", status_code=202)
async def cancel_run(
    run_id: UUID,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    actor: Annotated[Actor, Depends(get_actor)],
) -> CancelRunResponse:
    result = await command_bus.execute(CancelRun(run_id=run_id, actor=actor))
    return CancelRunResponse.model_validate(result)
```

## 9. 数据库迁移规范

- 每个 schema 变化一个独立 Alembic revision；
- revision 名描述业务变化，不用 `update table`；
- migration 禁止导入应用 ORM model；
- 大表变更采用 expand/migrate/contract；
- 新的非空列先 nullable/backfill，再加约束；
- migration 在空库和上一个 release 数据库上测试；
- 不修改已发布 migration；
- downgrade 至少能撤回 schema，数据不可逆要明确注释；
- pgvector extension 在首个 migration 显式创建。

提交前：

```powershell
uv run alembic upgrade head
uv run alembic downgrade -1
uv run alembic upgrade head
```

## 10. 新增工具

1. 定义稳定工具名，如 `repository.search_code`；
2. 用 Pydantic 定义 input/output；
3. 指定 risk、timeout、最大输出和幂等性；
4. 实现 adapter，不暴露原始 SDK 对象；
5. 加 Policy rule；
6. 添加 capability 和 approval 测试；
7. 加成功、超时、取消、超大输出、非法路径测试；
8. 注册到 Agent profile 的 allowlist；
9. 如通过 MCP，加入 MCP 契约测试；
10. 在 Tool Inspector 中加入展示映射。

任何工具默认不可用，只有注册且被 Agent profile 允许后才能调用。

## 11. 新增 Agent

每个 Agent profile 至少包含：

```yaml
key: review_agent
version: 1
purpose: Review a proposed code change against task acceptance criteria.
model_policy: quality
prompt_version: review-v1
allowed_tools:
  - repository.read_file
  - repository.search_code
  - repository.get_diff
max_iterations: 8
output_schema: ReviewResult
verifier: review_result_verifier
```

实现步骤：

1. 定义职责和非职责；
2. 定义结构化输出，而不是先写长 Prompt；
3. 选择最小工具 allowlist；
4. 建立至少 5 个 deterministic case；
5. 实现 Prompt template；
6. 经 Harness 接入，Agent 不直接 new SDK；
7. 加 budget、timeout、cancel 和 schema repair；
8. 接入 Graph registry；
9. 在 UI 展示 Agent profile/version；
10. 加入 evaluation suite。

## 12. 新增 Graph 或节点

1. 定义 node input/output schema；
2. 实现 `NodeHandler`，外部依赖通过 context ports；
3. 声明 retry、timeout、checkpoint 和 compensation；
4. 在版本化 LangGraph `StateGraph` factory 中注册；
5. 运行 LangGraph compile 和项目级 registry 校验；
6. 为每条 conditional edge 和 interrupt/resume 路径写测试；
7. 验证循环有上限；
8. 验证 crash 后重入；
9. 发布新的不可变 Graph version；
10. 旧 Run 继续使用旧版本，不热切换。

节点不得通过任意字符串跳转；返回受约束的 route enum。

## 13. 前端新增页面

1. 定义路由和 URL 状态；
2. 复用 generated API type；
3. 建 query key 和 hook；
4. 明确 loading/empty/error/permission/retry；
5. 实现 feature 组件；
6. MSW 覆盖成功和错误；
7. 测试键盘操作和 focus；
8. 对 Monaco/Graph/Chart 懒加载；
9. 必要时添加 E2E；
10. 检查没有复制服务端状态到 Zustand。

页面组件只编排，不把所有请求和业务判断塞进一个几百行文件。

## 14. API 与事件契约流程

### 14.1 REST

后端 schema 变更后：

```powershell
uv run python scripts/export_openapi.py
pnpm --filter web generate:api
git diff -- apps/web/src/shared/api/generated
```

CI 再生成一次并要求工作树无差异，防止忘记提交生成类型。

### 14.2 SSE

每个 event 有：`type`、`schema_version`、`run_id`、`seq`、`occurred_at` 和 typed payload。

兼容规则：

- 同版本只能增加可选字段；
- 删除、重命名、语义变化必须升 schema version；
- 前端必须忽略已知事件的未知可选字段；
- 未知事件 type 可记录后跳过；
- 已知 type 的未知 schema version 不可猜测，刷新快照并提示升级。

## 15. 测试命令

### 15.1 快速反馈

```powershell
uv run ruff check .
uv run pytest tests/unit -q
pnpm --filter web typecheck
pnpm --filter web test --run
```

### 15.2 提交前

```powershell
uv run ruff format --check .
uv run ruff check .
uv run mypy packages apps
uv run pytest tests/unit tests/integration tests/contract
pnpm --filter web lint
pnpm --filter web typecheck
pnpm --filter web test --run
pnpm --filter web build
```

### 15.3 发布前

```powershell
docker compose build
docker compose up -d
pnpm --filter web e2e
uv run python -m repoforge_worker.eval --suite release-gate
```

真实模型评测要记录模型 snapshot、参数、Prompt、Graph、代码 commit 和费用；失败不能通过简单 rerun 隐藏。

## 16. 测试夹具

维护三个独立样例仓库：

- `tiny_python_repo`：十几个文件，测试 parser/search；
- `buggy_service_repo`：已知 Bug 和测试，验证修复闭环；
- `unsafe_repo`：symlink、secret fixture、恶意文件名和 prompt injection 文本，验证安全。

Fake model 读取 request fixture 并按确定规则响应，支持注入：timeout、invalid JSON、tool loop、rate limit 和 partial stream。测试中不可默认调用收费模型。

## 17. 代码规范

### Python

- 全部公共边界有类型；
- 使用 async 只处理 I/O，不为形式滥用；
- domain error 与 infrastructure error 分离；
- 不用裸 `except Exception` 吞错；
- 不在 import 时读取外部资源；
- 不使用全局可变 singleton；
- 时间、UUID、模型和外部服务可注入；
- 单函数尽量保持单一职责。

### TypeScript

- `strict`，边界数据从 `unknown` 开始；
- 禁止业务代码使用 `any`；
- discriminated union 表示事件和状态；
- effect 只同步外部系统，不用于派生普通 state；
- mutation 的错误和 pending 状态必须可见；
- 组件 props 保持窄接口。

### SQL

- 所有查询带 owner/resource scope；
- 关键列表有稳定排序；
- 新查询用 `EXPLAIN (ANALYZE, BUFFERS)` 验证；
- JSONB 不是逃避建模的默认选择；
- 不把大日志和文件内容塞进主业务表。

## 18. Git 工作流

建议 trunk-based：

- `main` 始终可运行；
- 短分支：`feat/rf-023-run-sse`、`fix/rf-041-celery-redelivery`；
- 小而完整的 PR；
- Conventional Commit 可用但不强制，ticket ID 必须可追溯；
- 不把格式化、重构和功能变更混成一个巨大提交；
- migration、契约生成物和文档随功能同 PR。

PR 描述：

```markdown
## Goal
## Behavior change
## Design decisions
## Verification
## Risks / rollback
## Screenshots or traces
```

## 19. ADR

路径：`docs/adr/NNNN-short-title.md`。

```markdown
# ADR-NNNN: Title

Status: Proposed | Accepted | Superseded
Date: YYYY-MM-DD

## Context
## Decision
## Alternatives considered
## Consequences
## Migration / rollback
```

必须写 ADR 的变化：数据库替换、队列替换、状态机语义、认证模式、artifact 存储、Graph 版本策略、模型路由和安全边界。

## 20. CI/CD

建议 GitHub Actions 分层：

```text
changes
 ├─ backend-quality ─┐
 ├─ backend-tests ───┼─ docker-build ── e2e ── release-gate
 ├─ frontend-quality ┤
 └─ contract-drift ──┘
```

CI 使用 service container PostgreSQL + pgvector。缓存 uv/pnpm/Playwright browser，但 lockfile 是缓存键。secret 只注入需要真实评测的受保护 workflow。

镜像：

- `repoforge-api:<git-sha>`
- `repoforge-worker:<git-sha>`
- `repoforge-repository-mcp:<git-sha>`
- `repoforge-web:<git-sha>`

禁止只发布 `latest` 而无法回滚。

## 21. Docker Compose

服务：

| Service | 暴露 | 持久化 | 说明 |
|---|---|---|---|
| `postgres` | 5432 local only | named volume | pgvector image |
| `redis` | 6379 local only | AOF volume | Celery broker、cache、Pub/Sub |
| `api` | 8000 | artifact/workspace mount | REST/SSE |
| `worker` | none | 同一受控 mount | Celery + LangGraph + Agent/工具 |
| `beat` | none | none | outbox、清理和维护调度 |
| `flower` | 5555 local only | none | 开发环境 Celery 监控 |
| `repository-mcp` | internal | workspace read/write by policy | MCP tools |
| `web` | 5173 dev / 8080 prod | none | SPA |

生产镜像使用非 root 用户；API 与 Worker 可以来自同一 Python base image，但 entrypoint 不同。Redis 开启 AOF、禁止淘汰 broker key，并为 Celery broker/result/cache 使用不同 logical database 或 key prefix。不要把模型密钥 bake 入镜像。

## 22. 发布检查清单

- [ ] 所有迁移在升级路径通过；
- [ ] lockfile 已提交且镜像使用固定依赖；
- [ ] OpenAPI、SSE、MCP contract 无漂移；
- [ ] unit/integration/contract/E2E 通过；
- [ ] release eval 不低于基线阈值；
- [ ] 安全 fixture 和 path escape 测试通过；
- [ ] Worker kill/recovery 演练通过；
- [ ] 模型/Prompt/Graph/parser/index 版本可追溯；
- [ ] 日志中无 secret；
- [ ] README、架构图和演示步骤更新；
- [ ] 数据库和 artifact 有备份/恢复说明；
- [ ] 已知问题和回滚命令记录。

## 23. Definition of Done

一个功能只有同时满足以下条件才算完成：

- 验收标准可以从 UI/API 实际执行；
- 领域、权限、失败和并发边界已考虑；
- 类型检查、lint 和相关测试通过；
- API/事件/工具 schema 已更新；
- 日志、指标和审计足以排障；
- 没有泄露 secret 或扩大路径/命令权限；
- 用户可理解 loading、success、failure 和 recovery；
- 文档或 ADR 已同步；
- Demo 不依赖开发者手工改数据库。

## 24. 常见故障

### Celery Worker 一直不取任务

检查 Redis、Celery queue routing、Worker 订阅队列、outbox 的 `published_at`、task name 和 JSON serialization。Flower 只能帮助观察，最终 Run 状态仍以 PostgreSQL 为准。

### SSE 有重复事件

网络重连允许重复，前端按 `(run_id, seq)` 去重。不要以“绝不重复”为假设设计 reducer。

### Run 卡在 running

检查 Celery task、Worker heartbeat、LangGraph `thread_id`、最近 checkpoint、节点 timeout 和 pending tool invocation。恢复任务必须复用同一 `thread_id`，不能创建一条新 Graph Run 掩盖旧状态。

### 索引结果漂移

确认 commit、parser、grammar、chunker 和 embedding model 版本一致；不同版本不得写入同一 revision。

### AsyncSession 错误

检查是否把一个 Session 传给 `asyncio.gather` 的多个 task。每个并发 task 使用独立 UoW/Session。

### 前端状态回退

检查 SSE seq 是否乱序、Query refetch 是否用旧快照覆盖新投影。快照应带 `last_event_seq`，只接受不早于当前 committed seq 的结果。

## 25. 求职演示脚本

控制在 8–12 分钟：

1. 30 秒说明问题：普通 Agent 不可审计、不可恢复、容易越权；
2. 展示架构：API、Worker、PostgreSQL event/job、Graph、MCP；
3. 导入样例仓库并展示 Tree-sitter + hybrid search；
4. 提交 Bug，实时看 Graph 和多 Agent 分工；
5. 打开计划审批，解释 capability/action hash；
6. 查看 worktree Diff、测试和 verifier；
7. 中途 kill Celery Worker，展示消息重投和 LangGraph checkpoint 恢复；
8. 展示事件、Token、费用和 artifact 审计；
9. 展示评测 A/B 和退化门禁；
10. 总结设计取舍：采用主流 Redis/Celery/LangGraph，但暂不引入 Kafka/K8s。

演示价值来自可靠性和取舍，不来自同时打开很多炫目界面。

## 26. 首批 20 个可执行 Ticket

| 顺序 | Ticket | 产出 | 验收 |
|---:|---|---|---|
| 1 | RF-B001 scaffold | Python/TS workspace | clean install 通过 |
| 2 | RF-B002 compose-infra | PostgreSQL + pgvector + Redis | health healthy |
| 3 | RF-B003 settings | typed settings | 缺配置 fail fast |
| 4 | RF-B004 telemetry | JSON log/request id | API/Worker 可关联 |
| 5 | RF-B005 db-uow | async engine/UoW | rollback 测试 |
| 6 | RF-B006 initial-schema | Alembic 核心表 | up/down/up |
| 7 | RF-B007 repositories-api | Repository CRUD | path 越界拒绝 |
| 8 | RF-B008 tasks-runs-api | Task/Run 创建 | transaction 原子 |
| 9 | RF-B009 celery-outbox | Celery 队列、outbox、幂等 | 重投不重复副作用 |
| 10 | RF-B010 run-events | seq + append + Redis 通知 | 并发 seq 唯一 |
| 11 | RF-F001 web-shell | Router/layout/query | 三栏响应布局 |
| 12 | RF-B011 sse | 补读/heartbeat | 断线续传 |
| 13 | RF-F002 run-timeline | SSE reducer/UI | 重复/缺口处理 |
| 14 | RF-B012 langgraph-core | StateGraph/PostgresSaver/interrupt | crash recovery |
| 15 | RF-F003 graph-view | React Flow + inspector | 状态同步 |
| 16 | RF-B013 tool-policy | registry/policy | 默认拒绝 |
| 17 | RF-B014 approval | action hash/decision | 参数变化失效 |
| 18 | RF-F004 approval-ui | card + conflict | 不乐观批准 |
| 19 | RF-B015 git-worktree | safe Git/process | 无 shell/path escape |
| 20 | RF-F005 diff-view | Monaco Diff | 风险标记可见 |

完成这 20 项后，项目已经具备可展示的 durable Agent 骨架；下一批再进入索引、检索和模型 Agent。

