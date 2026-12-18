# RepoForge 从零开始 —— 面向初学者的完整指南

> 本文档面向没有 AI Agent 开发经验的初学者。我们假设你了解基本的 Python 和 Web 开发概念，但不需要知道什么是 LangGraph、什么是 Agent Loop。

---

## 目录

1. [这是什么？](#1-这是什么)
2. [核心概念（10 分钟理解）](#2-核心概念)
3. [系统架构（一张图看懂）](#3-系统架构)
4. [代码目录结构（在哪里改什么）](#4-代码目录结构)
5. [开发环境搭建（5 步启动）](#5-开发环境搭建)
6. [一次完整的 Bug 修复流程](#6-一次完整的-bug-修复流程)
7. [关键技术点详解](#7-关键技术点详解)
8. [常见问题](#8-常见问题)

---

## 1. 这是什么？

**RepoForge** 是一个"AI 编程助手工作台"——你导入一个代码仓库，告诉它你的需求（"修复这个 Bug"、"这个函数是干什么的？"），它就能自动分析代码、制定方案、修改代码、运行测试，并生成审查报告。

可以把 RepoForge 想象成一个"只会写代码的 AI 同事"：
- 你告诉它要做什么
- 它先研究代码（Research）
- 然后制定计划（Plan）
- 你来审批计划（Approval）
- 它在隔离环境修改代码（Coding）
- 运行测试验证（Test）
- 审查自己写的东西（Review）
- 最后给你一份完整报告

---

## 2. 核心概念

### 2.1 什么是 Agent？

Agent（智能体）是一段**能自主决策和执行**的程序。不同于普通的"问答式 AI"（你问一句它答一句），Agent 可以：

1. **思考**当前应该做什么
2. **调用工具**（读文件、搜索代码、运行测试）
3. **观察**工具执行结果
4. **根据结果调整**下一步行动
5. 重复直到完成目标

这个循环叫 **Agent Loop**（智能体循环）：
```
问模型「你现在应该做什么？」→ 模型说「我需要看看这个文件」
→ 你读取文件内容给模型 → 模型说「问题在第 45 行，我来修改」
→ 你执行修改 → 模型说「改好了，运行测试验证一下」
→ 测试通过 → 模型说「任务完成！」
```

### 2.2 什么是 AgentGraph？

AgentGraph（工作流图）就像一个**流程图**，定义了 Agent 应该按什么步骤工作：

```
开始
  ↓
验证输入（检查任务描述是否合理）
  ↓
检索上下文（四路混合检索代码 + 加载仓库规则与历史经验）
  ↓
复杂度路由器（零 LLM 自动分流）
  ├─ 明确单文件小改（Fast Path）→ 轻量快速计划（跳过研究与规划两轮 LLM）─┐
  └─ 中大型/跨模块改动（Full Path）→ 研究 Agent → 计划 Agent ────────────┤
                                                                         ↓
计划验证（确定性核验文件存在且无越权路径）
  ↓
审批门（暂停！等用户确认方案）
  ↓
编码 Agent（隔离环境修改代码；多文件计划自动触发受控并行 Multi-Agent DAG）
  ↓
测试 Agent（在沙箱中运行测试）
  ↓
审查 Agent（密钥扫描 + 越界改动拦截 + 代码质量审查）
  ↓
结果验证（四层最终检查）
  ↓
结束
```

### 2.3 什么是 Tool（工具）？

工具是 Agent 的"手"——Agent 不能直接操作系统，只能通过工具来做事情。

RepoForge 内置的工具包括：
- `repository.read_file` - 读取文件
- `repository.search_files` / `repository.search_code` - 搜索文件与代码
- `workspace.edit_file` - 精准局部替换（主力改码工具，带唯一性校验）
- `workspace.write_file` / `workspace.apply_patch` - 新建文件或应用代码补丁
- `workspace.run_tests` - 在沙箱中运行测试

### 2.4 什么是 Policy Engine（安全策略）？

Policy Engine 是"守门员"——每次 Agent 想执行一个操作，都要先过安全检查：

| 操作 | 默认策略 | 说明 |
|------|---------|------|
| 读取文件 | ✅ 自动允许 | 只看不改，安全 |
| 搜索代码 | ✅ 自动允许 | 同上 |
| 修改工作区文件 | ⚠️ 需要审批 | 用户确认后才允许 |
| 运行测试 | ⚠️ 需要审批 | 沙箱中执行 |
| 删除文件 | ❌ 拒绝 | 太危险了 |
| 访问网络 | ❌ 拒绝 | 防止数据泄露 |

### 2.5 什么是 Checkpoint（快照）？

Checkpoint 是"游戏存档"——Agent 每完成一个步骤，系统自动保存当前状态。如果服务器崩溃了，重启后可以从最近的 Checkpoint 继续，不会从头再来。

```
Step 1 完成 → [自动存档]
Step 2 完成 → [自动存档]
Step 3 执行中... → 💥 服务器崩溃！
重启 → 从 Step 2 的存档恢复 → 继续 Step 3
```

### 2.6 什么是 Vector/Embedding（向量嵌入）？

计算机不理解"这段代码是做什么的？"这种自然语言问题。

解决办法：把代码转成**数字向量**（一串数字），相似的代码有相似的向量。这样当你问"如何处理超时"，系统能找到向量最接近的代码块——即使没有匹配到任何关键词。

```
"处理请求超时" → [0.12, 0.87, -0.34, ...] → 找最相似的代码向量 → timeout_handler.py 第 23 行
```

---

## 3. 系统架构（一张图看懂）

```
你的浏览器 (React 前端)
    │
    ├─ HTTP 请求（获取仓库列表、任务状态）
    ├─ SSE（实时事件推送——Agent 每步操作的进度）
    │
    ▼
FastAPI (API 网关)
    │ 负责接收请求、转发给后端、推送事件
    │
    ├──► PostgreSQL (数据库)
    │    存储：仓库信息、任务、运行状态、事件记录、代码索引、向量
    │
    ├──► Redis + Celery (任务队列)
    │    负责：异步执行耗时的 Agent 任务
    │    └─ Celery Worker
    │        └─ LangGraph (Agent 工作流引擎)
    │            ├─ Agent Loop (思考-行动循环)
    │            ├─ Checkpoint (崩溃恢复)
    │            └─ Tool Executor (执行工具)
    │
    └──► Repository MCP (外部工具服务器)
        提供：文件读写、代码搜索、测试运行
```

**关键规则**：PostgreSQL 是唯一的事实来源。如果 Redis 的数据丢了，可以从数据库完全恢复。

---

## 4. 代码目录结构

```
dsh/                                    # 项目根目录
│
├── docs/                               # 📚 设计文档
│   ├── REPOFORGE_PROJECT_DESIGN.md      #   - 产品需求文档
│   ├── AGENT_FRAMEWORK_DESIGN.md        #   - Agent 框架设计
│   ├── ARCHITECTURE.md                  #   - 架构概览（本文档的上级）
│   ├── QUICKSTART.md                    #   - 快速启动指南
│   └── docs/
│       ├── TECH_STACK.md                #   - 技术选型
│       ├── BACKEND_DESIGN.md            #   - 后端详细设计
│       ├── FRONTEND_DESIGN.md           #   - 前端详细设计
│       ├── MEMORY_SYSTEM.md             #   - 记忆系统设计
│       └── DEVELOPMENT_GUIDE.md         #   - 开发指南
│
├── apps/                               # 🚀 可运行的应用程序
│   ├── api/                            #   FastAPI 后端入口
│   │   └── src/repoforge_api/
│   │       ├── main.py                 #   - 应用主入口
│   │       └── routes/                 #   - API 路由
│   │           ├── repositories.py     #     仓库 CRUD
│   │           ├── tasks.py            #     任务 CRUD
│   │           └── runs.py             #     运行管理 + SSE 事件流
│   │
│   ├── worker/                         #   Celery Worker 入口
│   │   └── src/repoforge_worker/
│   │       ├── celery_app.py           #   - Celery 配置
│   │       └── tasks.py                #   - 异步任务定义
│   │
│   ├── repository_mcp/                 #   MCP 工具服务器（外部工具）
│   │
│   └── web/                            #   React 前端
│       └── src/
│           ├── app/                    #   - 路由器、Provider
│           ├── features/               #   - 功能页面
│           │   ├── repositories/       #     仓库管理
│           │   ├── tasks/              #     任务管理
│           │   ├── runs/               #     运行工作台
│           │   ├── graph/              #     Graph 可视化
│           │   └── approvals/          #     审批面板
│           └── shared/                 #   - 共享代码（API 客户端等）
│
├── packages/                           # 📦 核心业务逻辑
│   └── repoforge_core/
│       └── src/repoforge_core/
│           ├── shared/                 #   基础设施
│           │   ├── domain/errors.py    #   - 领域错误
│           │   ├── application/uow.py  #   - 工作单元（事务管理）
│           │   └── infrastructure/     #   - 数据库、配置
│           │
│           ├── repositories/           #   仓库管理
│           │   └── domain/models.py    #   - 仓库、符号、代码块 ORM 模型
│           │
│           ├── runs/                   #   运行管理
│           │   ├── domain.py           #   - 运行状态机
│           │   ├── events.py           #   - 事件定义
│           │   └── orm_models.py       #   - Task/Run/Event ORM 模型
│           │
│           ├── agents/                 #   Agent 核心
│           │   ├── model_provider.py   #   - 模型适配（LLM 调用）
│           │   ├── profiles.py         #   - Agent 配置档案
│           │   ├── harness.py          #   - Agent 执行外壳
│           │   ├── budget_ledger.py    #   - 预算管理
│           │   └── verifier.py         #   - 结果验证器
│           │
│           ├── graphs/                 #   AgentGraph 工作流
│           │   ├── definitions.py      #   - Graph 静态蓝图定义
│           │   └── langgraph_impl.py   #   - LangGraph 执行实现（含复杂度路由器与并行编码接线）
│           │
│           ├── multiagent/             #   受控多智能体协作（已接入 coding_agent）
│           │   ├── coordinator.py      #   - 任务拆解、DAG 编译与结果汇总
│           │   ├── executor.py         #   - ParallelDAGExecutor 拓扑波次并行执行器
│           │   ├── permissions.py      #   - 权限单调衰减交集与层级预算预留
│           │   └── profiles.py         #   - 6 类专业角色与并发上限定义
│           │
│           ├── tools/                  #   工具系统
│           │   ├── registry.py         #   - 工具注册表
│           │   ├── builtin.py          #   - 内置工作区与仓库工具（含 edit_file）
│           │   └── policy.py           #   - 安全策略引擎
│           │
│           ├── mcp/                    #   双模 MCP 客户端、漂移检测与 MCPToolBridge
│           │
│           ├── indexing/               #   AST + Tree-sitter 增量代码索引
│           ├── graphrag/               #   AST 代码依赖图与社区摘要
│           ├── retrieval/              #   四路混合检索引擎与二阶段重排
│           │   └── engine.py           #   - FTS + 向量 + 符号 + GraphRAG + RRF
│           │
│           ├── memory/                 #   分层记忆系统（L2 仓库规则 + L4 经验库）
│           │   └── orm_models.py       #   - 记忆 ORM 模型
│           │
│           ├── evolutions/             #   受控自我进化闭环（信号/挖掘/安全门禁/回滚）
│           │
│           └── evaluations/            #   评测系统
│               └── orm_models.py       #   - 评测 ORM 模型
│
├── migrations/                         # 🗄️ 数据库迁移
│   └── versions/0001_initial.py        #   - 初始建表
│
├── tests/                              # 🧪 测试
│   ├── unit/                           #   单元测试
│   ├── integration/                    #   集成测试
│   ├── contract/                       #   契约测试
│   └── e2e/                            #   端到端测试
│
├── pyproject.toml                      # Python 项目配置
├── compose.yaml                        # Docker Compose（一键启动所有服务）
└── pnpm-workspace.yaml                 # 前端 monorepo 配置
```

---

## 5. 开发环境搭建

### 前置要求

| 工具 | 版本 | 验证 |
|------|------|------|
| Python | 3.12+ | `python --version` |
| uv | latest | `uv --version` |
| Node.js | 22.12+ | `node --version` |
| pnpm | 10.x | `pnpm --version` |
| Docker | latest | `docker --version` |

### 5 步启动

**第 1 步：启动数据库**

```bash
docker compose up -d postgres redis
```

这会启动 PostgreSQL（含 pgvector）和 Redis。

**第 2 步：安装 Python 依赖**

```bash
uv sync --all-groups
```

**第 3 步：初始化数据库**

```bash
uv run alembic upgrade head
```

这会创建所有的表。

**第 4 步：启动后端 API**

```bash
# 终端 1：启动 FastAPI
uv run uvicorn repoforge_api.main:app --reload --port 8000

# 终端 2：启动 Celery Worker
uv run celery -A repoforge_worker.celery_app worker --loglevel=INFO --queues=agent_runs,indexing,evaluations,maintenance
```

**第 5 步：启动前端**

```bash
# 终端 3
pnpm install --frozen-lockfile
pnpm --filter web dev
```

打开浏览器访问 http://localhost:5173

### 验证一切正常

```bash
# 检查后端
curl http://localhost:8000/api/health
# 应返回: {"status":"healthy"}

# 检查前端
# 浏览器打开 http://localhost:5173/repositories
# 应看到仓库管理页面
```

---

## 6. 一次完整的 Bug 修复流程

假设你的项目有一个 Bug：`order.py` 中，订单金额为负数时仍然可以创建订单。

### 第 1 步：导入仓库

在 RepoForge 前端点击"导入仓库"，填写你的项目路径。

系统会在后台异步索引代码——解析符号、生成向量、建立检索索引。

### 第 2 步：创建任务

创建类型为 "Bug 修复" 的任务：

```
标题: 修复订单金额为负数时仍能创建订单
描述: 在 order.py 的 create_order 函数中，参数 amount 没有校验是否为负数。
      如果传入负数，应该抛出 ValueError。
```

### 第 3 步：Agent 工作流启动

点击"启动 Run"后，Agent 开始按以下流程工作：

1. **验证输入** → 检查任务描述是否完整
2. **检索上下文** → 在代码库中搜索 `order.py`、`create_order`、`amount` 等关键词
3. **研究 Agent** → 读取相关代码，理解 `create_order` 的逻辑，确认 Bug 确实存在
4. **计划 Agent** → 制定修改方案："在第 43 行后添加 `if amount < 0: raise ValueError`"
5. **审批门** → ⏸️ 暂停！在界面上显示修改计划，等待你批准
6. **你点击"批准"** → ▶️ 继续执行
7. **编码 Agent** → 在隔离工作区修改 `order.py`
8. **测试 Agent** → 运行相关测试
9. **审查 Agent** → 审查代码变更
10. **结果验证** → 最终检查测试通过、Diff 正确

### 第 4 步：查看结果

完成后你会看到：
- 代码 Diff（改了什么）
- 测试报告（测试是否通过）
- 审查报告（有什么建议）
- 最终验证结论（pass/fail）

你可以决定是否将变更应用到你的原仓库。

---

## 7. 关键技术点详解

### 7.1 Transactional Outbox（事务发件箱）

这是一个保证"任务不丢失"的机制。

问题：如果 API 先存 Run 到数据库，再调用 Celery 发送任务，在这两步之间 API 崩溃了怎么办？Run 已经在数据库里，但永远不会被执行。

解决：**在同一个数据库事务中**完成所有操作：

```
BEGIN 事务
  ├─ INSERT INTO runs (...)       ← 创建 Run 记录
  ├─ INSERT INTO run_events (...)  ← 记录首个事件
  └─ INSERT INTO outbox_messages( topic='agent.run.requested' ) ← 写发件箱
COMMIT 事务        ← 要么全部成功，要么全部回滚
  ↓
Outbox Relay 读取未发送的消息
  ↓
调用 Celery 发布任务
  ↓
标记消息为"已发布"
```

如果 API 在 COMMIT 和"调用 Celery"之间崩溃，事务要么完整提交要么完全回滚，不会产生孤立 Run。

### 7.2 LangGraph Checkpoint（断点恢复）

LangGraph 是 Agent 工作流的执行引擎。每完成一个节点，它会自动保存状态到 PostgreSQL。

当你从审批门恢复时，LangGraph 从最近的 Checkpoint 读取状态，知道"已经执行到 approval_gate，下一步应该去 coding_agent"，不会重复执行之前的节点。

### 7.3 隔离工作区

Agent 的代码修改发生在独立的 worktree 中：

```
原仓库: D:\code\my-project\
隔离区: D:\repoforge-data\workspaces\{repo_id}\{run_id}\repo
```

Agent 永远碰不到你的原始代码。变更通过 Diff 展示给你，由你决定是否应用。

### 7.4 代码检索三路召回

当 Agent 问"订单创建函数在哪里？"时，系统从三个维度搜索：

1. **关键词搜索**（PostgreSQL 全文检索）：精确匹配 `create_order` 函数名
2. **语义搜索**（向量相似度）：理解"创建订单"的含义，找到相关的代码
3. **结构搜索**（代码符号关系图）：找到 `create_order` 调用了哪些函数

三路结果融合排序后返回最相关的片段。

### 7.5 Result Verifier（结果验证器）

Agent 的输出不是"看起来没问题"就可以通过的。Verifier 会进行多层验证：

- **确定性检查**：测试退出码是否为 0？文件是否真的被创建？
- **策略检查**：Token 用量是否超预算？修改范围是否在审批范围内？
- **证据完整性**：每个结论是否有 artifact 或 event 支撑？

只有 Verifier 返回 `pass`，Run 才能标记为成功。

---

## 8. 常见问题

### Q: 为什么 Agent 有时候会循环重复？

A: Agent 有 `max_iterations` 限制（默认 10-15 次）。如果达到上限还没完成，系统会自动终止。可以通过调整 Agent Profile 的 `max_iterations` 来控制。

### Q: 我的 API Key 安全吗？

A: API Key 只存储在服务端，不会进入日志、事件或数据库。前端永远看不到 API Key。系统使用 `SecretStr` 类型确保敏感信息在任何序列化时都被脱敏。

### Q: 怎么调试 Agent 的行为？

A: 每个 Run 都有完整的事件日志（`run_events` 表）。在 Run 详情页可以查看每一步决策：Agent 调了什么工具、模型返回了什么、Policy 怎么判断的。

### Q: 为什么用 PostgreSQL 做向量检索而不是专用的向量数据库？

A: MVP 阶段数据量和团队规模都不需要专用数据库。PostgreSQL + pgvector 完全够用，减少运维负担。当向量数量达到百万级且有明确的性能瓶颈时，再考虑专用方案。

### Q: 怎么添加新的 Agent？

A: 三步：
1. 在 `agents/profiles.py` 定义新 Agent 的 Profile
2. 在 `graphs/langgraph_impl.py` 添加新节点
3. 在 `graphs/definitions.py` 注册到 Graph 边中

---

## 9. 踩过的坑（真实案例）

这一节记录的都是**开发过程中真实踩到、并且已经修掉**的坑。
单独拎出来讲，是因为它们都不属于"语法错误"——
代码能跑、测试能过，但行为是错的，属于最难发现的那一类。

### 9.1 静态边 + `Command(goto=)` = 审批被绕过

审批门的写法是：

```python
async def approval_gate(state):
    decision = interrupt({"question": "批准这个计划吗？"})
    if decision["approved"]:
        return Command(goto="coding_agent")
    return Command(goto="finalize")
```

如果**同时**还有一行 `builder.add_edge("approval_gate", "coding_agent")`，
LangGraph 会把两条路都走掉——用户点了"拒绝"，代码照样被改。

> **教训**：用 `Command(goto=...)` 的节点，不要再给它加静态出边。
> 现在 `compile_software_change_graph` 里专门留了一条注释警告这件事。

### 9.2 pytest 会"顺着父目录"找到别人的配置

在隔离工作区里跑 `python -m pytest -q`，如果这个工作区恰好被放在
某个工程目录内部，pytest 会从工作区向上找 `pyproject.toml` / `pytest.ini`，
读到别人的 `testpaths = ["tests"]`，于是跑去收集**父工程**的测试。

表现是：被测仓库明明没问题，测试却报失败（还可能递归跑一整套别人的测试）。

> **解法**：显式传一个路径参数（`.`）。
> `testpaths` 只在"命令行没有任何路径参数"时才生效。
> 见 `tools/builtin.py` 的 `_run_tests`。

### 9.3 PATH 上的 `python` 不是你以为的那个 `python`

同一次排查里还发现了更隐蔽的一层：命令档案写的是 `python`，
交给 `shutil.which` 解析后拿到的是**系统 Python**，
里面根本没装 pytest，于是每次测试都返回
`No module named pytest`——而 Agent 会把它理解成"代码有问题"，
接着开始瞎改代码。

> **解法**：优先用工作区自带的 `.venv`，否则用当前进程的解释器
> （`sys.executable`）。见 `WorkspaceToolExecutor._python_for_workspace`。
>
> **教训**：任何"让子进程干活"的地方，都要明确指定解释器/运行时，
> 依赖 PATH 就等于依赖运气。

### 9.4 `exactOptionalPropertyTypes` 与 React 天生不合

打开这个 TS 选项后，`{ foo?: string }` 不再允许传 `foo: undefined`。
而 React Query 的 `data` 类型是 `T | undefined`，
于是每个 `<Comp x={query.data?.x} />` 都要额外写 `x: string | undefined`。

> **取舍**：保留 `strict` + `noUncheckedIndexedAccess`（这两个抓真 bug），
> 关掉 `exactOptionalPropertyTypes`（噪音大于收益）。
> 配置里写了原因，别无缘无故再打开。

### 9.5 vitest 2 + vite 6 的类型不兼容

`vitest@2` 内部依赖 `vite@5`，项目装的是 `vite@6`。
类型检查时会看到一大段
`UserConfig is not assignable to UserConfig`
——两个同名类型来自不同版本的 vite。

> **解法**：把 vitest 升到 3.x（支持 vite 5/6）。

### 9.6 SSE 的 `event:` 字段会让 `onmessage` 收不到事件

如果服务端写成：

```
event: node.started
data: {...}
```

浏览器端的 `source.onmessage` 会**完全收不到**——
因为带 `event:` 的消息只会分发给 `addEventListener("node.started", ...)`。
RepoForge 的做法是只用默认事件：

```
id: 12
data: {"seq":12,"type":"node.started","payload":{...}}
```

前端统一用 `source.on("*", ...)` 解包 `{seq,type,payload}`，
再按 `type` 自己分发。这样事件类型永远不会和传输层耦合。

### 9.7 同一个 ORM 属性叫 `metadata` 会撞 SQLAlchemy 保留字

`Base.metadata` 是 SQLAlchemy 自己的元数据对象。
模型里再定义一个 `metadata` 列，会触发 `SAWarning`，
并且在某些版本下直接行为异常。

> **解法**：Python 属性改名 `attributes`，
> 但用 `mapped_column("metadata")` 保留原来的数据库列名——
> 表结构不用动，代码也不再报警。

---

## 下一步

- 阅读 [QUICKSTART.md](./QUICKSTART.md) 了解如何快速启动
- 阅读 [ARCHITECTURE.md](./ARCHITECTURE.md) 了解架构设计
- 查看 `tests/unit/` 中的测试了解各模块用法
- 查看 `packages/repoforge_core/` 中的源码（代码有详细注释）