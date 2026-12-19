# RepoForge 架构概览（初学者指南）

> 如果你想快速理解 RepoForge 是如何工作的，阅读本文档。

---

## 1. 一句话概括

Repoforge 是一个**给 AI Agent 配备代码仓库理解与修改能力**的平台。你可以把它想象成一个"AI 编程助手的工作台"——它不仅能回答问题，还能实际修改代码、运行测试、并自我审查。

---

## 2. 整体架构图

```
┌─────────────────────────────────────────────────────────┐
│                     你的浏览器                           │
│                  (React 前端界面)                        │
└──────────┬──────────────────────────────────────────────┘
           │ HTTP/REST (查询状态)
           │ SSE (实时事件流)
           ▼
┌──────────────────────────────────────┐
│            FastAPI (API 网关)        │  ← 薄层，不做重活
│   - 接收用户请求                     │
│   - 返回任务状态                     │
│   - 推送实时事件                     │
└──────┬──────────────┬────────────────┘
       │              │
       │ 写入         │ 发布任务
       ▼              ▼
┌─────────────┐  ┌──────────────────────────────┐
│ PostgreSQL  │  │  Redis + Celery (任务队列)    │
│ (事实来源)  │  │                              │
│             │  │  ┌─────────────────────────┐ │
│ - 业务数据  │  │  │  Celery Worker           │ │
│ - 事件记录  │  │  │  (执行实际工作的进程)    │ │
│ - 向量索引  │  │  │                          │ │
│ - 记忆存储  │  │  │  ┌────────────────────┐ │ │
│ - 图状态    │  │  │  │  Agent Harness     │ │ │
└─────────────┘  │  │  │  (运行外壳)        │ │ │
                 │  │  │  └──────┬───────────┘ │ │
                 │  │  │         │             │ │
                 │  │  │  ┌──────▼───────────┐ │ │
                 │  │  │  │  AgentGraph       │ │ │
                 │  │  │  │  (LangGraph 实现) │ │ │
                 │  │  │  │  - 节点编排       │ │ │
                 │  │  │  │  - Checkpoint    │ │ │
                 │  │  │  │  - 暂停/恢复     │ │ │
                 │  │  │  └──────┬───────────┘ │ │
                 │  │  │         │             │ │
                 │  │  │  ┌──────▼───────────┐ │ │
                 │  │  │  │  Agent Loop       │ │ │
                 │  │  │  │  (思考-行动循环)  │ │ │
                 │  │  │  └──────┬───────────┘ │ │
                 │  │  │         │             │ │
                 │  │  │  ┌──────▼───────────┐ │ │
                 │  │  │  │  工具层           │ │ │
                 │  │  │  │  - Native Tools  │ │ │
                 │  │  │  │  - MCP Tools     │ │ │
                 │  │  │  │  - Policy Engine │ │ │
                 │  │  │  └──────────────────┘ │ │
                 │  └────────────────────────────┘ │
                 └─────────────────────────────────┘
```

---

## 3. 核心概念（5 分钟理解）

### 3.1 Agent Loop（智能体循环）

这是 Agent 的"大脑"——它循环执行 **思考 → 行动 → 观察** 的步骤：

```
while 还没完成:
    1. 模型思考（LLM 推理）：我应该做什么？
    2. 如果已经可以给出最终答案 → 退出循环
    3. 如果需要调用工具 → 先通过 Policy Engine 检查
    4. 如果需要用户批准 → 暂停，等待用户决定
    5. 执行工具 → 观察结果 → 回到步骤 1
```

### 3.2 AgentGraph（工作流程图）

把多个 Agent 节点连接成工作流。就像一个流程图：

```
开始
  → 验证输入 (validate_input)
  → 检索上下文 (retrieve_context: FTS + Vector + Symbol + AST Code GraphRAG + L2/L4 记忆)
  → 复杂度路由器 (complexity_router，零 LLM 成本自适应分流)
      ├── [Fast Path：明确单文件局部改动] → 轻量快速计划 (fast_plan，跳过 2 轮 LLM) ──┐
      └── [Full Path：中大型/跨模块改动]  → Research Agent → Plan Agent ───────────────┤
                                                                                      ▼
  → 确定性计划校验 (plan_verifier)
  → 等待用户批准 (approval_gate ←── 这里会调用 interrupt() 暂停)
  → Coding Agent (单文件直改 / 多文件自动触发 Coordinator + ParallelDAGExecutor 并行修改)
  → Test Agent (确定性沙箱运行测试 + 失败根因分析)
  → Review Agent (密钥扫描 + Plan Scope Drift 越界检查 + 语义审查)
  → 最终验证 (result_verifier)
  → 完成 (finalize + L4 经验沉淀)
```

### 3.3 Policy Engine（安全策略）

在执行任何危险操作前，Policy Engine 会检查：

| 操作类型 | 默认策略 |
|----------|---------|
| 读取文件 | ✅ 自动允许 |
| 搜索代码 | ✅ 自动允许 |
| 修改工作区文件 | ⚠️ 需要用户批准 |
| 执行测试 | ⚠️ 需要用户批准（沙箱中） |
| 访问网络 | ❌ 默认拒绝 |
| 删除文件 | ❌ 强制拒绝 |
| 修改用户原仓库 | ❌ 绝对禁止 |

### 3.4 Checkpoint（断点恢复）

每完成一个步骤，系统都会自动保存 Checkpoint（快照）。如果 Worker 进程崩溃，重启后可以从断点继续，不会重复执行已完成的写操作。

```
Step 3 完成 → 保存 Checkpoint
Step 4 完成 → 保存 Checkpoint
Worker 崩溃！→ 重启
从 Checkpoint 恢复 → 继续 Step 5
```

### 3.5 Transactional Outbox（事务发件箱）

这是保证"API 崩溃不丢任务"的机制：

```
数据库事务:
  ├─ 写入 Run 记录
  ├─ 写入首个事件
  └─ 写入 Outbox 消息
提交事务
  ↓
Outbox Relay 读取未发送的消息
  ↓
发布到 Celery 任务队列
  ↓
Worker 开始执行
```

如果 API 在"提交事务"和"发布任务"之间崩溃，事务要么完整完成，要么完全回滚。绝不会出现"Run 已创建但永远不会被执行"的情况。

---

## 4. 数据存储总览

| 存储 | 用途 |
|------|------|
| **PostgreSQL** | 所有事实数据：仓库、任务、运行、事件、记忆、审批 |
| **pgvector** | 代码和记忆的向量索引（语义搜索） |
| **Redis** | 任务队列 (Celery broker)、缓存、实时通知 (Pub/Sub) |
| **文件系统** | 隔离的 Git 工作区、Artifact 文件（Diff、测试报告等） |

**关键规则**：PostgreSQL 是唯一的事实来源。Redis 数据丢了可以从 PG 恢复。

---

## 5. 代码目录结构

```
repoforge/
├── apps/
│   ├── api/            # FastAPI REST/SSE 服务器（薄入口）
│   │   └── routes/     # 路由定义
│   ├── worker/         # Celery Worker（执行后台任务）
│   ├── repository_mcp/ # MCP 工具服务器（外部集成）
│   └── web/            # React 前端 SPA
│       └── src/
│           ├── app/    # 路由、Provider、ErrorBoundary
│           ├── features/ # 功能页面组件
│           └── shared/ # API 客户端、类型、工具函数
│
├── packages/
│   └── repoforge_core/ # 核心业务逻辑
│       └── src/repoforge_core/
│           ├── shared/       # 基础设施（配置、数据库、错误）
│           ├── runs/         # Run/Task/Approval/Artifact ORM、状态机、事件和租约
│           ├── graphs/       # Graph 静态蓝图与 LangGraph 可执行工作流（含复杂度路由器）
│           ├── agents/       # Agent Harness、Loop、Model 适配、Verifier
│           ├── contexts/     # 九层防注入上下文引擎（XML 逃逸清洗 + Prompt Cache 分离）
│           ├── multiagent/   # Coordinator、ParallelDAGExecutor 并行调度、权限单调衰减、预算预留
│           ├── tools/        # 工具 Registry、内置工具（含 edit_file）、PolicyEngine、沙箱
│           ├── mcp/          # 双模 MCP Client（stdio/HTTP）、漂移检测与 MCPToolBridge
│           ├── memory/       # L2 仓库硬规则与 L4 跨任务经验库（晋升/衰减/版本链）
│           ├── indexing/     # AST + Tree-sitter 代码索引与 Markdown 分块
│           ├── graphrag/     # AST 代码依赖图与标签传播社区摘要
│           ├── retrieval/    # 四路混合检索引擎 + Weighted RRF + 二阶段重排
│           ├── documents/    # 文档解析与结构化分块
│           ├── evolutions/   # 受控自我进化闭环（信号/挖掘/安全门禁/物化与回滚）
│           ├── repositories/ # 仓库、Git、隔离工作区管理
│           └── evaluations/  # 评测用例、消融实验与端到端基准执行器
│
├── migrations/        # Alembic 数据库迁移
├── tests/             # 测试套件
│   ├── unit/          # 单元测试
│   ├── integration/   # 集成测试
│   ├── contract/      # 契约测试
│   └── e2e/           # 端到端测试
├── docs/              # 设计文档
├── compose.yaml       # Docker Compose
├── pyproject.toml     # Python 项目配置
└── README.md
```

---

## 6. 一次完整的 Bug 修复流程

以"修复订单金额为负数时仍能创建订单的 Bug"为例：

```
1. 用户在 UI 提交任务
   ↓
2. API 创建 Run 并写入 Outbox
   ↓
3. Celery Worker 接收任务并启动 AgentGraph
   ↓
4. Retrieval Node: 四路并发检索相关代码（全文+向量+符号+AST Code GraphRAG）并加载 L2 规则 / L4 记忆
   ↓
4.5 Complexity Router: 零 LLM 复杂度路由（若明确指明唯一单文件如 order.py → Fast Path 直接合成计划跳过步骤 5~6；否则走完整流程）
   ↓
5. Research Agent: "Bug 在 order.py 第 45 行，缺少参数校验"
   ↓
6. Plan Agent: "需要在 order.py 第 43 行后添加 if amount < 0: raise ValueError"
   ↓
7. Plan Verifier: 确定性验证计划合理性（目标文件存在、无禁止路径）
   ↓
8. Approval Gate: ⏸️ 暂停！等待用户批准
   ↓
9. 用户在 UI 点击 "批准"
   ↓
10. Coding Agent: 在隔离工作区修改代码（单文件直改；若计划含 >=2 个独立文件则自动经 Coordinator + ParallelDAGExecutor 并发修改）
   ↓
11. Test Agent: 运行测试（在沙箱中）
   ↓
    如果测试失败 → 回到步骤 10（最多 2 次）
   ↓
12. Review Agent: 审查代码变更
   ↓
    如果需要修改 → 回到步骤 10（最多 2 次）
   ↓
13. Result Verifier: 最终验证（测试通过？文件正确？无禁止操作？）
   ↓
14. Finalize: 生成 Diff、测试报告和最终证据
   ↓
15. 用户查看 Diff 和报告，决定是否应用
```

**总预算限制**：最大 50 次工具调用、120000 Token、30 分钟。

---

## 7. 安全设计关键点

1. **隔离工作区**：Agent 的修改发生在独立的 Git worktree，不影响原仓库
2. **操作审批**：所有写操作必须经过用户批准
3. **路径防逃逸**：`Path.resolve()` + canonical containment check
4. **禁止 shell**：所有命令使用参数数组，不允许 `shell=True`
5. **命令白名单**：只允许预定义的命令在沙箱中执行
6. **幂等保护**：写操作使用幂等键，Worker 崩溃重试不会重复执行
7. **Secret 脱敏**：API Key 等敏感信息不进入日志、事件和数据库明文

---

## 8. 技术选型理由

| 技术 | 为什么选它 |
|------|-----------|
| **FastAPI** | Python 生态最流行的异步 Web 框架，支持 OpenAPI 自动生成 |
| **Celery + Redis** | 成熟的后台任务队列，支持重试和优先级 |
| **LangGraph** | 专门为 AI Agent 工作流设计，支持 Checkpoint 和 Interrupt |
| **PostgreSQL** | 一个数据库承担业务数据、全文检索、向量检索、事件存储 |
| **React + Vite** | 前端主流方案，不需要 SSR，Vite 开发体验极好 |
| **Docker Compose** | 本地一键启动所有服务 |

---

## 9. 如何扩展

RepoForge 的架构支持以下扩展方向（在 MVP 之后）：

1. **新 Agent**: 在 `packages/repoforge_core/src/repoforge_core/agents/profiles.py` 添加新 Profile
2. **新工具**: 在 `packages/repoforge_core/src/repoforge_core/tools/registry.py` 注册新 ToolSpec
3. **新 Graph**: 在 `packages/repoforge_core/src/repoforge_core/graphs/definitions.py` 定义新工作流
4. **新 MCP Server**: 参考 `apps/repository_mcp/` 创建新的 MCP 服务器
5. **新前端页面**: 在 `apps/web/src/features/` 下创建新的 Feature 模块

---

## 10. 下一步

- 阅读 [QUICKSTART.md](./QUICKSTART.md) 了解如何启动项目
- 阅读 [设计文档](./docs/) 了解详细设计
- 阅读 `tests/unit/` 中的单元测试，理解各模块的用法