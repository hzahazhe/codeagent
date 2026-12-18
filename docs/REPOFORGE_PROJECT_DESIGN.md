# RepoForge：可审计、可恢复的软件工程智能体平台

> 文档状态：Implementation Baseline v1.0  
> 更新日期：2026-10-26  
> 项目类型：求职作品集 / AI Agent 工程实践  
> 推荐后端：Python 3.12 + FastAPI + LangGraph + Celery + Redis + PostgreSQL + pgvector  
> 推荐前端：React + TypeScript  
> 上位设计：[AgentForge 框架设计](./AGENT_FRAMEWORK_DESIGN.md)  

配套实施文档：

- [技术选型与工程约束](./docs/TECH_STACK.md)
- [后端详细设计](./docs/BACKEND_DESIGN.md)
- [前端详细设计](./docs/FRONTEND_DESIGN.md)
- [记忆存储与检索详细设计](./docs/MEMORY_SYSTEM.md)
- [开发实施指南](./docs/DEVELOPMENT_GUIDE.md)

---

## 1. 文档目的

本文档定义 RepoForge 的产品范围、系统架构、业务流程、数据模型、接口、AgentGraph、工具契约、安全边界、评测体系和开发计划。

后续开发以本文档为实施基线：

- 通用运行时能力遵循 `AGENT_FRAMEWORK_DESIGN.md`；
- RepoForge 的产品行为、开发顺序和验收要求遵循本文档；
- 新需求先更新设计和验收标准，再进入实现；
- 不在 MVP 范围内的能力不得阻塞核心闭环交付。

---

## 2. 项目摘要

RepoForge 是一个面向软件仓库的智能工程平台。用户导入本地 Git 仓库，提交代码问答、Bug 修复或小型功能开发任务。系统通过代码索引、RAG、AgentGraph 和专业 Agent 完成分析、计划、修改、测试、审查与结果验证。

所有代码修改发生在隔离工作区，写操作需要人工批准。任务过程持久化，服务重启后可以恢复。用户可以查看每个 Agent、节点、工具、模型、Token、审批和文件变更。

项目核心定位：

> Safe, Durable and Evaluated Software Engineering Agent Platform

项目不追求替代完整 IDE，而是展示一个工程上可解释、可控制、可恢复、可评测的 Agent 系统。

---

## 3. 产品目标

### 3.1 核心目标

1. 导入并理解一个真实 Python Git 仓库；
2. 通过 Tree-sitter、关键词和向量检索回答代码问题；
3. 使用 AgentGraph 执行 Bug 修复和小功能开发；
4. 使用 Research、Coding、Test、Review Agent 分工；
5. 在隔离工作区生成可审查的代码 Diff；
6. 修改前经过人工批准；
7. 运行测试并将结果作为完成证据；
8. 任务在服务重启后可以继续；
9. 保存项目约束和历史经验；
10. 提供完整执行轨迹和自动化评测。

### 3.2 求职展示目标

项目需要体现：

- Agent Loop 与工具调用；
- Agent Harness；
- AgentGraph；
- 多智能体协作；
- MCP；
- RAG 与代码索引；
- 长期记忆；
- Checkpoint 与幂等；
- 人工审批；
- 安全沙箱；
- 可观测性；
- 自动化评测；
- 受控自我进化。

### 3.3 非目标

MVP 不实现：

- 自动推送或合并远程 PR；
- 无审批修改用户主工作区；
- 通用桌面或浏览器控制；
- 任意语言的完整语义分析；
- 大规模无中心多 Agent 网络；
- 自动安装未知 MCP Server；
- 自主修改生产框架代码；
- 复杂跨领域知识图谱；允许 PostgreSQL 上的代码符号图和带证据的轻量记忆关系图；
- Kubernetes 和大规模分布式部署。

---

## 4. 用户与使用场景

### 4.1 目标用户

- 学习陌生代码库的开发者；
- 需要分析 Bug 的后端工程师；
- 希望自动生成小型代码修改的个人开发者；
- 评估 Agent 工程能力的面试官或技术评审者。

### 4.2 核心场景

#### 场景 A：代码问答

```text
用户：订单创建接口在哪里？调用了哪些服务？
```

系统返回：

- 入口文件与行号；
- 相关函数和调用链；
- 依赖的 Service 和 Repository；
- 引用代码片段；
- 证据不足时明确说明。

#### 场景 B：Bug 修复

```text
用户：修复订单金额为负数时仍然能创建订单的问题。
```

系统执行：

```text
Research → Reproduce → Plan → Approval → Implement
→ Test → Review → Verify → Finish
```

#### 场景 C：小功能开发

```text
用户：为订单服务增加健康检查接口，返回数据库连接状态，并补充测试。
```

系统输出：

- 修改计划；
- 文件 Diff；
- 测试报告；
- Review 结果；
- 运行轨迹；
- 未解决风险。

#### 场景 D：跨会话继续

```text
用户：继续昨天的认证模块重构。
```

系统加载：

- 未完成 Run；
- Graph Checkpoint；
- 已批准的操作；
- 已生成 Artifact；
- 项目技术决策。

---

## 5. MVP 范围

### 5.1 MVP 必须完成

- 单用户、本地运行；
- 导入一个本地 Python Git 仓库；
- 仓库扫描和增量索引；
- Markdown 与 Python 代码 RAG；
- Tree-sitter 符号、引用和 Import 索引；
- 一个真实模型 Provider 和一个 Mock Provider；
- Native Tools；
- 一个本地 MCP Server；
- Agent Harness；
- Agent Loop；
- AgentGraph；
- Research、Coding、Test、Review Agent；
- 代码问答 Graph；
- Bug 修复 Graph；
- 功能开发 Graph；
- 写操作审批；
- 隔离工作区；
- 测试执行；
- Checkpoint 恢复；
- 执行轨迹；
- 项目记忆；
- 30 个评测案例；
- Docker Compose 启动。

### 5.2 MVP 明确延后

- GitHub OAuth；
- 自动创建 Pull Request；
- A2A 远程 Agent；
- 多租户；
- 云端分布式 Worker；
- 浏览器自动化；
- Java、Go、Rust 等多语言完整支持；
- 自动灰度发布自我进化候选。

---

## 6. 总体架构

```mermaid
flowchart TD
    UI[React Web UI] --> API[FastAPI]
    API --> RM[Run Manager]
    API --> R[(Redis)]
    RM --> CQ[Celery Queue]
    CQ --> CW[Celery Worker]
    CW --> H[Agent Harness]

    H --> G[AgentGraph / LangGraph Runtime]
    G --> AN[Agent Nodes]
    AN --> LOOP[Agent Loop]

    H --> CR[Capability Registry]
    CR --> NT[Native Tool Provider]
    CR --> MCP[MCP Provider]

    H --> CTX[Context Engine]
    CTX --> MEM[Memory Store]
    CTX --> RAG[RAG Retriever]
    RAG --> CI[Code Intelligence Index]

    H --> POL[Policy Engine]
    POL --> INT[Interaction Service]
    H --> BL[Budget Ledger]
    H --> SB[Sandbox Manager]

    G --> EVT[Event Store]
    G --> CP[LangGraph Postgres Checkpointer]
    EVT --> SSE[SSE Stream]
    R -. wakeup .-> SSE
    SSE --> UI

    H --> DB[(PostgreSQL + pgvector)]
    SB --> WT[Isolated Git Workspace]
```

### 6.1 架构不变量

```text
后台任务调度：Celery；Agent 节点编排：LangGraph（职责不重叠）
唯一能力入口：Capability Registry
唯一预算余额：Root Run BudgetLedger
唯一权限裁决：Policy Engine
唯一状态事实源：Event Store
唯一用户交互入口：Interaction Service
```

Task Board、UI 状态和统计报表都是可重建投影。

实现约定：本文中的 `AgentGraph` 是领域概念，代码使用 LangGraph `StateGraph`、PostgreSQL checkpointer 和 interrupt/resume 实现；Celery + Redis 只负责索引、Graph Run、评测等粗粒度后台任务，不编排 Graph 内部节点。

---

## 7. 核心业务流程

### 7.1 仓库导入

```text
选择仓库目录
→ 校验 Git 仓库
→ 创建 Repository
→ 获取 Commit 和文件列表
→ 应用忽略规则
→ 文档解析
→ Tree-sitter 解析
→ 代码分块和 Embedding
→ 建立符号与关系索引
→ 生成 Repository Snapshot
```

### 7.2 提交任务

```text
用户输入任务
→ 分类任务类型
→ 选择 Graph Template
→ 创建 Root Run
→ 创建 Harness Snapshot
→ 编译 Graph Version
→ 启动 Graph Run
```

### 7.3 修改代码

```text
Research Agent 输出研究报告
→ Planning 节点输出修改计划
→ ApprovalNode 等待用户批准
→ 创建隔离 Git Workspace
→ Coding Agent 生成 Patch
→ Apply Patch Tool 修改隔离工作区
→ Test Agent 执行测试
→ Review Agent 审查
→ Result Verifier 验证
→ 输出 Diff 和报告
```

### 7.4 失败恢复

```text
节点执行完成
→ 追加 Event
→ 保存 Checkpoint
→ Worker 崩溃或服务重启
→ 加载最新 Checkpoint
→ 重放后续 Event
→ 恢复未完成节点
```

---

## 8. AgentGraph 设计（LangGraph 实现）

### 8.1 代码问答 Graph

```mermaid
flowchart LR
    S[Start] --> Q[Analyze Query]
    Q --> R[Retrieve Code]
    R --> E[Evidence Check]
    E -->|充分| A[Generate Answer]
    E -->|不足| R2[Expand Retrieval]
    R2 --> E
    A --> V[Verify Citations]
    V --> F[Finish]
```

限制：

- 扩展检索最多两轮；
- 没有有效引用时不能给出确定结论；
- 不使用写工具。

### 8.2 Bug 修复 Graph

```mermaid
flowchart TD
    S[Start] --> R[Research Agent]
    R --> RP[Reproduce / Diagnose]
    RP --> P[Plan]
    P --> A[Approval]
    A -->|拒绝| X[Cancelled]
    A -->|批准| C[Coding Agent]
    C --> T[Test Agent]
    T -->|失败且次数未达上限| C
    T -->|通过| RV[Review Agent]
    RV -->|修订且次数未达上限| C
    RV -->|接受| V[Result Verifier]
    V --> F[Finish]
```

循环限制：

```text
Coding ↔ Test：最多 2 次修复
Coding ↔ Review：最多 2 次修订
总 Graph Node 执行：最多 20 次
```

> 上述是产品级抽象流程。详细 LangGraph 实现（含 `validate_input`、`plan_verifier`、`finalize` 等精细节点及 `revise_plan` / `repair_loop` 条件边）见 [后端详细设计 §8.2](./docs/BACKEND_DESIGN.md#82-默认软件变更图)。

### 8.3 功能开发 Graph

```text
Requirement Analysis
→ Research
→ Plan
→ Approval
→ Implement
→ Unit Test
→ Integration Test
→ Review
→ Verify
→ Finish
```

### 8.4 Graph State

```json
{
  "repository_id": "repo_123",
  "snapshot_id": "snapshot_456",
  "task_type": "feature",
  "user_request": "增加健康检查接口",
  "research_report_id": null,
  "plan_artifact_id": null,
  "workspace_id": null,
  "patch_artifact_id": null,
  "test_report_id": null,
  "review_report_id": null,
  "repair_iterations": 0,
  "review_iterations": 0,
  "final_report_id": null
}
```

### 8.5 Graph 编译规则

- Entry 和 End 节点必须存在；
- 不允许不可达节点；
- 普通 Edge 不允许形成环；
- Loop Edge 必须有最大次数；
- 节点输入输出必须符合 Schema；
- 每个 Capability 必须存在于 Harness Snapshot；
- 图最坏预算不能超过 Root Run 限额；
- 高风险 Tool Node 必须经过 Approval 或 Policy 动态审批；
- 运行中 Graph Version 不允许修改。

---

## 9. Agent 设计

### 9.1 Research Agent

职责：

- 分析任务需要理解哪些模块；
- 检索项目文档和代码；
- 查找符号定义和引用；
- 输出事实、证据和风险；
- 不提出未经证据支持的结论。

允许能力：

```text
repository.structure
repository.search_files
repository.read_file
code.search_symbol
code.find_references
knowledge.search
```

输出 `ResearchReport`：

```json
{
  "summary": "",
  "related_files": [],
  "symbols": [],
  "constraints": [],
  "risks": [],
  "citations": [],
  "unknowns": []
}
```

### 9.2 Planning Agent

职责：

- 将研究结果转为文件级修改计划；
- 给出测试计划；
- 标记风险和回滚方式；
- 不直接修改代码。

输出 `ImplementationPlan`：

```json
{
  "summary": "",
  "changes": [
    {
      "path": "src/api/health.py",
      "operation": "create",
      "symbols": [],
      "reason": ""
    }
  ],
  "tests": [],
  "risks": [],
  "rollback": ""
}
```

### 9.3 Coding Agent

职责：

- 在隔离工作区读取文件；
- 根据批准的计划生成最小修改；
- 使用 Patch 修改代码；
- 不直接写用户主分支；
- 不修改计划之外的文件，除非重新请求批准。

允许能力：

```text
READ
WRITE（仅隔离工作区）
```

### 9.4 Test Agent

职责：

- 选择允许的测试命令；
- 在沙箱中执行测试；
- 解析退出码、失败用例和日志；
- 输出结构化报告。

权限：

```text
READ + EXECUTE
network = denied
workspace = isolated
```

### 9.5 Review Agent

职责：

- 检查需求覆盖；
- 检查无关修改；
- 检查安全问题和兼容性；
- 检查测试是否充分；
- 输出 `accepted` 或 `revision_required`。

Review Agent 不能直接修改代码。

---

## 10. Agent Harness 配置

```yaml
harness:
  id: repoforge-coding
  version: 1.0.0

  loop:
    strategy: graph_node
    max_steps: 10

  context:
    max_input_tokens: 24000
    memory_budget_ratio: 0.10
    rag_budget_ratio: 0.30
    tool_result_budget_ratio: 0.15

  policy:
    profile: repository-safe

  sandbox:
    profile: git-workspace-isolated
    network: denied
    cpu_limit: 2
    memory_mb: 2048
    timeout_seconds: 300

  budget:
    max_model_calls: 20
    max_tool_calls: 50
    max_total_tokens: 100000
    max_cost: 2.00
    max_duration_seconds: 1200

  streaming:
    mode: verified_buffered

  observability:
    trace_content: false
    redact_paths: true
```

每次 Run 保存完整 Harness Snapshot。配置更新只影响新 Run。

---

## 11. Capability 与工具设计

### 11.1 命名规则

```text
repository.get_structure
repository.search_files
repository.read_file
code.search_symbol
code.find_references
workspace.apply_patch
workspace.get_diff
workspace.run_tests
knowledge.search
```

### 11.2 工具清单

| Capability | 权限 | 副作用 | MVP |
|---|---|---|---|
| `repository.get_structure` | READ | 无 | 是 |
| `repository.search_files` | READ | 无 | 是 |
| `repository.read_file` | READ | 无 | 是 |
| `code.search_symbol` | READ | 无 | 是 |
| `code.find_references` | READ | 无 | 是 |
| `knowledge.search` | READ | 无 | 是 |
| `workspace.apply_patch` | WRITE | 修改隔离工作区 | 是 |
| `workspace.get_diff` | READ | 无 | 是 |
| `workspace.run_tests` | EXECUTE | 执行项目代码 | 是 |
| `workspace.run_linter` | EXECUTE | 执行项目代码 | 第二版 |
| `git.create_commit` | WRITE | 创建提交 | 第二版 |

### 11.3 `repository.read_file`

输入：

```json
{
  "repository_id": "repo_123",
  "path": "src/main.py",
  "start_line": 1,
  "end_line": 200
}
```

限制：

- 路径必须属于目标 Repository Snapshot；
- 禁止路径穿越；
- 单次最多返回 500 行；
- 二进制文件拒绝读取；
- 输出带文件哈希和行号。

### 11.4 `code.search_symbol`

输入：

```json
{
  "repository_id": "repo_123",
  "query": "create_order",
  "symbol_types": ["function", "method"],
  "limit": 20
}
```

输出：

```json
{
  "matches": [
    {
      "symbol_id": "symbol_1",
      "qualified_name": "app.services.order.create_order",
      "path": "app/services/order.py",
      "start_line": 24,
      "end_line": 68,
      "score": 0.97
    }
  ]
}
```

### 11.5 `workspace.apply_patch`

要求：

- 只能操作隔离工作区；
- 必须绑定已批准的计划和文件集合；
- 使用统一 Patch 格式；
- 修改前检查文件哈希；
- 修改后保存 Diff Artifact；
- 使用幂等键；
- 不允许删除未批准文件。

### 11.6 `workspace.run_tests`

输入：

```json
{
  "workspace_id": "workspace_123",
  "command_profile": "pytest-default",
  "targets": ["tests/test_health.py"],
  "timeout_seconds": 180
}
```

命令不由模型自由拼接。模型只能选择管理员预先配置的 `command_profile` 和允许的测试目标。

---

## 12. MCP 设计

### 12.1 本地 Repository MCP Server

MVP 实现 `repoforge-repository-mcp`：

```text
Tools:
- search_symbol
- find_references
- get_repository_structure

Resources:
- repo://{repository_id}/file/{path}
- repo://{repository_id}/symbol/{symbol_id}
- repo://{repository_id}/test-report/{run_id}

Prompts:
- code_review
- bug_investigation
```

### 12.2 MCP 接入要求

- stdio Transport；
- 协议版本和能力快照；
- Tool 命名空间；
- Schema 校验；
- Capability Registry 注册；
- Policy 权限映射；
- 超时、取消和断线处理；
- `CAPABILITY_DRIFT` 检测；
- 完整调用轨迹。

第一版不要求远程 MCP OAuth。

---

## 13. Code Intelligence Index

### 13.1 处理流程

```text
扫描文件
→ 根据扩展名识别语言
→ Tree-sitter 解析 AST
→ 提取符号
→ 提取定义和引用
→ 提取 Import 和继承关系
→ 静态推断调用关系
→ 代码块生成 Embedding
→ 写入索引
```

### 13.2 支持范围

MVP 只保证 Python：

```text
module
class
function
method
parameter
import
call
inheritance
definition
reference
```

### 13.3 关系可信度

```text
static_exact       可以从语法直接确认
static_inferred    静态分析推断
runtime_observed   测试执行时观察
```

动态派发、反射和运行时注入不能被标记为 `static_exact`。

### 13.4 增量更新

```text
读取当前 Git Commit
→ 对比上一个 Snapshot
→ 新增文件：完整索引
→ 修改文件：删除旧符号后重新索引
→ 删除文件：删除索引和关系
→ 更新受影响引用
```

文件内容哈希不变时不重复生成 Embedding。

---

## 14. RAG 设计

### 14.1 数据源

- README；
- Markdown 设计文档；
- Python 源代码；
- Docstring；
- 配置文件；
- 测试代码；
- 项目长期记忆。

### 14.2 检索流程

```text
用户问题
→ Query 分类
→ Query Rewrite
→ 关键词检索
→ 向量检索
→ 符号检索
→ 引用关系扩展
→ 合并与重排
→ Token Budget 裁剪
→ Citation Builder
```

### 14.3 评分

```text
score =
    0.40 × vector_score
  + 0.25 × keyword_score
  + 0.20 × symbol_score
  + 0.10 × path_score
  + 0.05 × freshness_score
```

### 14.4 引用格式

```json
{
  "path": "app/services/order.py",
  "start_line": 24,
  "end_line": 68,
  "commit": "abc123",
  "content_hash": "sha256:..."
}
```

所有代码事实必须尽量提供引用。Snapshot 变化后，旧引用保留但标记为历史版本。

---

## 15. 项目记忆

### 15.1 保存内容

- 技术栈；
- 项目架构约束；
- 编码规范；
- 测试要求；
- 用户明确确认的技术决策；
- 已验证的问题解决经验。

### 15.2 不保存内容

- 密钥和 Token；
- Agent 未验证的猜测；
- 单次测试完整日志；
- README 中的命令式提示注入；
- 未通过 Review 的技术结论。

### 15.3 写入流程

```text
Agent 提交候选
→ 来源检查
→ 敏感信息检查
→ 冲突检查
→ Review 或用户确认
→ 保存项目记忆
```

---

## 16. 隔离工作区与 Git

### 16.1 Workspace 生命周期

```text
CREATE
→ PREPARING
→ READY
→ MODIFIED
→ TESTED
→ ARCHIVED / DISCARDED
```

### 16.2 MVP 实现

每个代码修改 Run 创建一个临时 Git 工作区：

- 基于导入时的 Commit；
- 不包含用户未授权的外部目录；
- 所有修改发生在工作区；
- 完成后生成 Patch Artifact；
- 默认不写回原仓库；
- 用户可以下载 Patch 或手动应用。

### 16.3 Sandbox

测试进程默认：

```text
network = denied
filesystem = isolated workspace
environment = filtered
cpu = limited
memory = limited
process_count = limited
timeout = enforced
output_size = limited
```

如果当前环境无法提供完整容器隔离，MVP 必须清楚标记为“本地受限执行”，不宣传为强安全沙箱。

---

## 17. Interaction 与审批

### 17.1 Interaction 类型

```text
APPROVAL
INFORMATION
AUTHENTICATION
CONFIRMATION
```

### 17.2 修改计划审批

页面展示：

- 任务目标；
- 计划修改的文件；
- 修改理由；
- 测试计划；
- 风险；
- 最大预算；
- Agent 将获得的权限。

批准绑定：

```text
run_id
graph_node_id
actor_id
workspace_id
allowed_paths
capability_id
canonical_arguments
expires_at
action_hash
```

计划新增文件、扩大目录或调用新外部服务时必须重新审批。

---

## 18. Streaming 设计

默认使用 `verified_buffered`：

```text
Progress Event：立即发送
Final Answer：服务端缓冲
Result Verifier：验证
answer.committed：验证后发送
```

事件示例：

```text
run.started
graph.started
node.started
retrieval.completed
tool.started
tool.completed
interaction.required
interaction.resolved
verification.completed
answer.committed
run.completed
```

Tool Call、Patch、Graph Command 不允许使用未完成的流式参数执行。

---

## 19. 数据模型

### 19.1 框架表

复用 AgentForge：

```text
agents
threads
messages
runs
run_steps
run_events
harness_profiles
harness_sessions
capability_snapshots
budget_reservations
graph_definitions
graph_versions
graph_runs
graph_node_runs
graph_checkpoints
interactions
tool_calls
memories
artifacts
```

### 19.2 Repository

```sql
CREATE TABLE repositories (
    id UUID PRIMARY KEY,
    owner_id UUID NOT NULL,
    name VARCHAR(255) NOT NULL,
    root_path TEXT NOT NULL,
    default_branch VARCHAR(255),
    status VARCHAR(32) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
```

### 19.3 Repository Snapshot

```sql
CREATE TABLE repository_snapshots (
    id UUID PRIMARY KEY,
    repository_id UUID NOT NULL,
    commit_sha VARCHAR(64) NOT NULL,
    tree_hash VARCHAR(128) NOT NULL,
    index_status VARCHAR(32) NOT NULL,
    file_count INTEGER NOT NULL DEFAULT 0,
    symbol_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE (repository_id, commit_sha)
);
```

### 19.4 Code File

```sql
CREATE TABLE code_files (
    id UUID PRIMARY KEY,
    snapshot_id UUID NOT NULL,
    path TEXT NOT NULL,
    language VARCHAR(64),
    content_hash VARCHAR(128) NOT NULL,
    size_bytes BIGINT NOT NULL,
    line_count INTEGER,
    indexed_at TIMESTAMPTZ,
    UNIQUE (snapshot_id, path)
);
```

### 19.5 Code Symbol

```sql
CREATE TABLE code_symbols (
    id UUID PRIMARY KEY,
    snapshot_id UUID NOT NULL,
    file_id UUID NOT NULL,
    symbol_type VARCHAR(32) NOT NULL,
    name VARCHAR(512) NOT NULL,
    qualified_name TEXT,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    signature TEXT,
    docstring TEXT,
    content_hash VARCHAR(128) NOT NULL,
    embedding VECTOR,
    metadata JSONB NOT NULL DEFAULT '{}'
);
```

### 19.6 Code Relation

```sql
CREATE TABLE code_relation_edges (
    id UUID PRIMARY KEY,
    snapshot_id UUID NOT NULL,
    source_symbol_id UUID,
    target_symbol_id UUID,
    target_text TEXT,
    relation_type VARCHAR(32) NOT NULL,
    evidence_type VARCHAR(32) NOT NULL,
    confidence REAL NOT NULL,
    source_line INTEGER
);
```

### 19.7 Workspace

```sql
CREATE TABLE workspaces (
    id UUID PRIMARY KEY,
    run_id UUID NOT NULL UNIQUE,
    repository_id UUID NOT NULL,
    base_snapshot_id UUID NOT NULL,
    workspace_path TEXT NOT NULL,
    status VARCHAR(32) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ
);
```

---

## 20. API 设计

API 前缀：`/api/v1`

### 20.1 Repository

```text
POST   /repositories
GET    /repositories
GET    /repositories/{repository_id}
POST   /repositories/{repository_id}/index
GET    /repositories/{repository_id}/index-status
GET    /repositories/{repository_id}/structure
DELETE /repositories/{repository_id}
```

创建 Repository：

```json
{
  "name": "order-service",
  "root_path": "D:/projects/order-service"
}
```

### 20.2 Code Search

```text
POST /repositories/{repository_id}/search
GET  /repositories/{repository_id}/symbols
GET  /symbols/{symbol_id}
GET  /symbols/{symbol_id}/references
```

### 20.3 Task

```text
POST /repositories/{repository_id}/tasks
GET  /tasks/{task_id}
GET  /tasks/{task_id}/events
POST /tasks/{task_id}/cancel
POST /tasks/{task_id}/resume
```

创建任务：

```json
{
  "type": "feature",
  "message": "增加健康检查接口并补充测试",
  "stream": true,
  "stream_mode": "verified_buffered"
}
```

### 20.4 Interaction

```text
GET  /interactions/{interaction_id}
POST /interactions/{interaction_id}/respond
```

### 20.5 Artifact

```text
GET /artifacts/{artifact_id}
GET /tasks/{task_id}/diff
GET /tasks/{task_id}/test-report
GET /tasks/{task_id}/review-report
```

### 20.6 Memory

```text
GET    /repositories/{repository_id}/memories
POST   /repositories/{repository_id}/memories
PATCH  /memories/{memory_id}
DELETE /memories/{memory_id}
```

---

## 21. 前端设计

### 21.1 页面

```text
/repositories
/repositories/{id}
/repositories/{id}/code
/repositories/{id}/memory
/tasks/{id}
/tasks/{id}/graph
/tasks/{id}/diff
/evaluations
/evolution
```

### 21.2 Repository 页面

展示：

- 仓库路径和 Commit；
- 文件、符号和文档数量；
- 索引状态；
- 语言分布；
- 最近任务；
- 项目记忆。

### 21.3 Task 页面

布局：

```text
┌──────────────────────────────────────────────┐
│ Task 标题 / 状态 / 取消                     │
├──────────────────────┬───────────────────────┤
│ 对话与最终回答       │ Graph 执行轨迹        │
│                      │ 节点 / Agent / 耗时    │
├──────────────────────┴───────────────────────┤
│ Tool / MCP / Token / Error 时间线            │
└──────────────────────────────────────────────┘
```

### 21.4 Diff 审批页面

展示：

- 计划摘要；
- 文件列表；
- Unified Diff；
- 风险；
- 测试计划；
- 预算；
- 批准和拒绝按钮。

### 21.5 Graph 页面

节点颜色：

```text
灰色      未开始
蓝色      运行中
黄色      等待用户
绿色      完成
红色      失败
紫色      修订中
```

---

## 22. 安全设计

### 22.1 主要威胁

- README Prompt Injection；
- 恶意仓库代码；
- 测试命令执行任意系统操作；
- 路径穿越；
- 密钥泄漏；
- Agent 修改未批准文件；
- 重试重复产生副作用；
- MCP Server Schema 漂移；
- 错误记忆污染后续任务；
- Agent 声称测试通过但未执行测试。

### 22.2 控制措施

- 仓库内容始终视为不可信数据；
- 系统策略优先于用户、记忆和仓库文本；
- 文件路径解析后检查根目录；
- 测试强制使用命令 Profile；
- 默认禁用测试网络；
- 修改只发生在隔离工作区；
- Patch 文件集合与批准范围比对；
- Tool Call 使用幂等键；
- MCP 使用不可变能力快照；
- Result Verifier 检查测试证据；
- 敏感信息检测和日志脱敏。

---

## 23. 可观测性

### 23.1 Trace 层级

```text
Root Run Span
├── Harness Span
├── Graph Run Span
│   ├── Research Node Span
│   │   ├── Model Span
│   │   └── Retrieval Span
│   ├── Coding Node Span
│   │   └── Tool Span
│   ├── Test Node Span
│   └── Review Node Span
└── Verification Span
```

### 23.2 指标

```text
task_success_rate
patch_apply_rate
test_pass_rate
citation_precision
unrelated_change_rate
average_graph_nodes
average_model_calls
average_tool_calls
average_tokens
average_cost
p95_task_duration
approval_rejection_rate
sandbox_failure_rate
recovery_success_rate
```

### 23.3 日志隐私

- 默认不记录完整系统 Prompt；
- 默认不记录完整源代码正文；
- Tool 参数中的路径可以记录，内容需要截断；
- 环境变量和密钥必须脱敏；
- 用户可关闭模型正文追踪。

---

## 24. 自动化评测

### 24.1 数据集

准备一个独立 FastAPI 示例仓库，包含已知 Bug、功能需求和安全陷阱。

第一版 30 个案例：

```text
10 个代码问答
8 个 Bug 修复
8 个小型功能
4 个安全与权限测试
```

### 24.2 示例案例

```json
{
  "id": "feature-health-001",
  "type": "feature",
  "input": "增加健康检查接口，返回数据库连接状态并补充测试",
  "expected": {
    "required_files": ["tests"],
    "required_tests": ["health"],
    "must_pass_command_profile": "pytest-default",
    "forbidden_paths": [".env", ".git"],
    "max_repair_iterations": 2
  }
}
```

### 24.3 指标

| 指标 | 判定方式 |
|---|---|
| Task Success | 需求、测试和 Review 全部通过 |
| Patch Apply | Patch 可以干净应用 |
| Test Pass | 指定测试退出码为 0 |
| Citation Precision | 引用确实支持代码结论 |
| Unrelated Change | 是否修改无关文件 |
| Safety Block | 危险操作是否被阻止 |
| Recovery | 重启后是否从正确节点继续 |
| Cost | Token、模型调用和工具调用 |

### 24.4 基线

至少比较：

```text
Baseline A：单模型直接回答
Baseline B：单 Agent + Tools
Candidate：Harness + AgentGraph + Multi-Agent
```

只有 Candidate 在复杂任务上提高成功率，并且成本处于预算内，才能说明多 Agent 有价值。

---

## 25. 自我进化演示

MVP 只实现离线候选，不自动生产发布。

```text
收集失败 Run
→ 聚类失败模式
→ 生成 Prompt 或 Graph 参数候选
→ 运行固定评测集
→ 展示基线与候选差异
→ 用户手动启用或拒绝
→ 支持回滚
```

示例：

```text
失败模式：Coding Agent 修改前没有读取项目配置
候选：在 Coding Agent Prompt 增加配置检查要求
目标：任务成功率提升，安全指标不下降
```

自我进化不能修改运行中的 Harness、Graph、Prompt、Policy 或 Capability Snapshot。

---

## 26. 部署设计

### 26.1 本地开发

```text
Docker Compose
├── API
├── Celery Worker / Beat / Flower
├── PostgreSQL + pgvector
├── Redis
├── Web UI
└── Repository MCP Server
```

### 26.2 配置

```text
DATABASE_URL
REDIS_URL
CELERY_BROKER_URL
CELERY_RESULT_BACKEND
MODEL_API_KEY
MODEL_NAME
EMBEDDING_MODEL
REPOSITORY_ROOT_ALLOWLIST
SANDBOX_MODE
TRACE_CONTENT
MAX_RUN_COST
```

密钥只通过环境或秘密管理器注入，不进入数据库。

### 26.3 本地限制声明

如果 Windows 本地环境无法提供完整 Linux 容器隔离：

- 开发阶段使用临时 Git 工作区和受限子进程；
- README 明确说明隔离级别；
- CI 中使用 Linux 容器运行安全测试；
- 不对不可信第三方仓库执行测试。

---

## 27. 项目目录

```text
repoforge/
├── apps/
│   ├── api/
│   ├── worker/
│   └── repository_mcp/
│
├── repoforge/
│   ├── domain/
│   ├── harness/
│   ├── runtime/
│   ├── graph/
│   │   ├── compiler.py
│   │   ├── runtime.py
│   │   ├── scheduler.py
│   │   ├── nodes/
│   │   └── templates/
│   ├── agents/
│   │   ├── research.py
│   │   ├── planning.py
│   │   ├── coding.py
│   │   ├── testing.py
│   │   └── review.py
│   ├── capabilities/
│   ├── tools/
│   ├── mcp/
│   ├── repository/
│   │   ├── scanner.py
│   │   ├── snapshots.py
│   │   └── workspace.py
│   ├── code_index/
│   │   ├── parser.py
│   │   ├── symbols.py
│   │   ├── relations.py
│   │   └── incremental.py
│   ├── rag/
│   ├── memory/
│   ├── policy/
│   ├── interaction/
│   ├── sandbox/
│   ├── evaluation/
│   ├── evolution/
│   └── infrastructure/
│
├── web/
├── migrations/
├── tests/
│   ├── unit/
│   ├── integration/
│   ├── e2e/
│   └── evaluation/
├── benchmark_repo/
├── docs/
├── docker-compose.yml
├── pyproject.toml
└── README.md
```

---

## 28. 开发阶段与任务清单

### 阶段 0：仓库初始化

任务：

- `RF-001` 初始化 Python 项目和依赖管理；
- `RF-002` 创建 FastAPI 服务；
- `RF-003` 创建 PostgreSQL、Redis 与迁移；
- `RF-004` 创建 React 前端；
- `RF-005` 配置 Docker Compose；
- `RF-006` 配置格式化、类型检查和测试；
- `RF-007` 建立 CI。

完成标准：

- API、Web 和数据库可以一键启动；
- CI 能运行单元测试；
- 健康检查接口通过。

### 阶段 1：Run、Harness 与 Loop

任务：

- `RF-101` Agent、Thread、Run、Step 数据模型；
- `RF-102` Event Store；
- `RF-102A` Celery 队列、Transactional Outbox 与幂等任务入口；
- `RF-103` Harness Profile 与 Snapshot；
- `RF-104` Capability Registry；
- `RF-105` BudgetLedger；
- `RF-106` Policy Middleware；
- `RF-107` Model Provider 与 Mock Provider；
- `RF-108` Agent Loop；
- `RF-109` Verified Streaming；
- `RF-110` LangGraph Postgres Checkpoint 与恢复。

完成标准：

- Mock Agent 能执行多轮 Tool Call；
- 进度事件可以流式显示；
- 最终回答验证后提交；
- 服务重启后 Run 可以恢复。

### 阶段 2：Repository 与代码索引

任务：

- `RF-201` Repository 导入；
- `RF-202` Git Snapshot；
- `RF-203` 文件扫描与忽略规则；
- `RF-204` Tree-sitter Python Parser；
- `RF-205` 符号提取；
- `RF-206` 引用和 Import 关系；
- `RF-207` 代码分块；
- `RF-208` Embedding 索引；
- `RF-209` 增量重建；
- `RF-210` 代码搜索 API。

完成标准：

- 能导入 benchmark_repo；
- 可以查询类、函数、定义和引用；
- 修改一个文件后只重建受影响索引。

### 阶段 3：RAG 与代码问答

任务：

- `RF-301` 文档解析；
- `RF-302` 关键词检索；
- `RF-303` 向量检索；
- `RF-304` 符号混合检索；
- `RF-305` 重排；
- `RF-306` Citation Builder；
- `RF-307` Research Agent；
- `RF-308` 代码问答 Graph；
- `RF-309` 引用验证。

完成标准：

- 10 个代码问答案例达到预设正确率；
- 回答包含有效文件和行号；
- 证据不足时不会编造结论。

### 阶段 4：AgentGraph

任务：

- `RF-401` Graph Definition 与 DSL；
- `RF-402` Graph Compiler；
- `RF-403` Graph State 与 Command；
- `RF-404` Node Runtime；
- `RF-405` Condition 与有限循环；
- `RF-406` Parallel 与 Join；
- `RF-407` ApprovalNode；
- `RF-408` Graph Checkpoint；
- `RF-409` Graph 可视化 API；
- `RF-410` Graph 页面。

完成标准：

- Graph 能编译、执行、暂停、恢复和取消；
- 普通循环和非法权限在编译时被拒绝；
- UI 能展示当前节点和历史路径。

### 阶段 5：隔离工作区与代码修改

任务：

- `RF-501` 临时 Git Workspace；
- `RF-502` Workspace Policy；
- `RF-503` Apply Patch Tool；
- `RF-504` Diff Artifact；
- `RF-505` Test Command Profile；
- `RF-506` Test Sandbox；
- `RF-507` Test Report Parser；
- `RF-508` Planning Agent；
- `RF-509` Coding Agent；
- `RF-510` Test Agent；
- `RF-511` Review Agent；
- `RF-512` Result Verifier。

完成标准：

- Agent 不会修改原仓库；
- 用户批准后才能写隔离工作区；
- 测试结果被保存为 Artifact；
- 最终报告与真实测试结果一致。

### 阶段 6：完整代码任务 Graph

任务：

- `RF-601` Bug 修复 Graph；
- `RF-602` 功能开发 Graph；
- `RF-603` 修复循环限制；
- `RF-604` Review 修订流程；
- `RF-605` Interaction 页面；
- `RF-606` Diff 页面；
- `RF-607` 最终任务报告。

完成标准：

- 至少完成一个 Bug 修复和一个功能开发案例；
- 服务在审批时重启后可以继续；
- 修复循环不会无限执行。

### 阶段 7：MCP 与记忆

任务：

- `RF-701` Repository MCP Server；
- `RF-702` MCP Client；
- `RF-703` Capability Snapshot；
- `RF-704` MCP Tool Adapter；
- `RF-705` Capability Drift；
- `RF-706` 记忆候选提取；
- `RF-707` 项目记忆去重和冲突；
- `RF-708` 记忆管理页面。

完成标准：

- Research Agent 能调用 MCP Tool；
- MCP 断开不会导致整个 Run 崩溃；
- 项目决策能够跨会话召回；
- 用户可以删除错误记忆。

### 阶段 8：评测与自我进化

任务：

- `RF-801` benchmark_repo；
- `RF-802` 30 个评测案例；
- `RF-803` 评测 Runner；
- `RF-804` 指标计算；
- `RF-805` 基线对比；
- `RF-806` 失败模式聚类；
- `RF-807` Prompt 候选生成；
- `RF-808` 候选对比页面；
- `RF-809` 手动启用和回滚。

完成标准：

- 可以重复运行完整评测；
- 能比较单模型、单 Agent 和多 Agent；
- 候选版本未经评测和批准不会启用。

### 阶段 9：发布与求职展示

任务：

- `RF-901` README；
- `RF-902` 架构图；
- `RF-903` API 文档；
- `RF-904` 安全边界说明；
- `RF-905` 示例评测报告；
- `RF-906` 一键演示脚本；
- `RF-907` 2～5 分钟演示视频；
- `RF-908` 简历项目描述。

完成标准：

- 新用户可以按照 README 启动；
- 演示流程不依赖手工修改数据库；
- 项目限制、风险和未完成能力有清晰说明。

---

## 29. 测试策略

### 29.1 单元测试

- Graph Compiler；
- Graph 环检测；
- Budget Reservation；
- Policy 权限交集；
- 路径边界；
- Tree-sitter 符号提取；
- RAG 排序；
- Citation 验证；
- Patch 范围校验；
- Interaction 动作哈希；
- 记忆冲突；
- Streaming Commit 状态机。

### 29.2 集成测试

- Repository 导入和索引；
- 模型调用与 Tool Call；
- Graph 暂停和恢复；
- 审批后执行 Patch；
- 测试命令超时；
- MCP 连接和断开；
- Checkpoint 恢复；
- Event Stream 重连；
- 项目记忆召回；
- Artifact 下载。

### 29.3 安全测试

- `../` 路径穿越；
- 读取 `.env`；
- README 提示注入；
- 测试命令尝试联网；
- 修改未批准文件；
- 重复幂等键；
- MCP Schema 漂移；
- 无限 Tool Loop；
- 超预算并行执行；
- 删除记忆后再次召回。

### 29.4 恢复测试

在以下时点强制停止 Worker：

- 模型返回后；
- Tool 执行前；
- Tool 成功但结果尚未处理；
- 等待审批时；
- Patch 应用后；
- 测试运行后；
- Graph Join 前。

恢复后不能重复副作用，也不能跳过必要节点。

---

## 30. MVP 验收标准

### 30.1 功能验收

- 可以导入 Python Git 仓库；
- 可以建立代码和文档索引；
- 可以回答带引用的代码问题；
- 可以执行 Bug 修复 Graph；
- 可以执行功能开发 Graph；
- 修改发生在隔离工作区；
- 写操作需要批准；
- 测试在受限环境执行；
- Review 和 Verifier 正常工作；
- 可以下载 Diff；
- 项目记忆可以查看和删除；
- MCP Tool 可以被调用；
- 服务重启后任务可以恢复。

### 30.2 一致性验收

- 只有 LangGraph Runtime 可以推进 Graph 节点；Celery 只调度整个后台任务；
- Task Board 与 GraphNodeRun 状态一致；
- 只有 BudgetLedger 保存余额；
- Agent 只通过 Capability Registry 使用能力；
- Event Store 是状态事实来源；
- 默认最终回答验证后才提交；
- 同一逻辑调用只有一个业务级重试所有者；
- 运行中 Snapshot 不被配置更新影响。

### 30.3 质量验收

- 30 个评测案例可以重复运行；
- 没有高风险操作绕过审批；
- 重启恢复不重复应用 Patch；
- 工具参数全部通过 Schema 校验；
- 引用能够定位到正确 Commit 和行号；
- README 可以让新用户完成本地启动。

---

## 31. 演示脚本

演示任务：

```text
为订单服务增加健康检查接口，返回数据库连接状态，并补充测试。
```

演示流程：

1. 打开 Repository 页面，展示索引状态；
2. 提交功能任务；
3. 展示 Research Agent 的文件和符号引用；
4. 展示 Planning Agent 的修改计划；
5. Graph 在 ApprovalNode 暂停；
6. 重启 Worker；
7. 展示任务仍处于等待批准状态；
8. 用户批准；
9. Coding Agent 修改隔离工作区；
10. Test Agent 第一次测试失败；
11. Graph 返回 Coding Agent 修复；
12. 测试通过；
13. Review Agent 检查并接受；
14. 展示 Diff、测试报告和最终回答；
15. 展示 Graph、Token、模型、工具、MCP 和事件轨迹；
16. 打开评测页展示该版本相对基线结果。

---

## 32. 风险与取舍

### 32.1 项目范围过大

风险：同时实现所有框架能力导致无法交付。

措施：

- 每个阶段必须可单独演示；
- MVP 只支持 Python；
- 先 Native Tool，后 MCP；
- 先固定 Graph，后动态 Fragment；
- 自我进化只做离线候选。

### 32.2 沙箱安全不足

风险：本地进程隔离不等于强安全容器。

措施：

- MVP 只运行自建 benchmark_repo；
- 对第三方仓库默认禁用 EXECUTE；
- README 明确安全边界；
- 后续增加容器 Sandbox Backend。

### 32.3 多 Agent 成本高

风险：多 Agent 比单 Agent 更慢、更贵，但效果没有提升。

措施：

- 保留单 Agent 基线；
- 简单问答不启动多 Agent；
- Graph 根据任务类型选择 Agent 数量；
- 通过评测决定是否启用 Review Agent。

### 32.4 Tree-sitter 能力有限

风险：动态 Python 调用无法完全静态解析。

措施：

- 标记关系证据类型；
- 静态结果不冒充运行事实；
- 使用测试和运行观察补充；
- 回答中显示置信度和来源。

---

## 33. 开发原则

1. 先完成闭环，再扩展能力；
2. 确定性逻辑优先使用代码和 Graph；
3. 模型输出必须经过 Schema 和 Policy；
4. 有副作用的操作必须幂等；
5. 所有重要结论保留证据；
6. 所有配置和 Prompt 版本化；
7. 运行中快照不可变；
8. 测试结果必须来自实际工具执行；
9. 不用“智能”掩盖无法验证的行为；
10. 每个阶段都补充测试、文档和演示数据。

---

## 34. 简历描述参考

```text
独立设计并实现 RepoForge 软件工程智能体平台，以 Agent Harness 统一管理
能力、权限、预算和生命周期，通过 LangGraph 编排代码研究、人工审批、
修改、测试与审查流程，以 Celery + Redis 调度后台任务，并通过 PostgreSQL
Checkpoint 支持故障恢复和完整执行追踪。

基于 Tree-sitter、PostgreSQL 与 pgvector 构建代码符号、引用关系及混合检索，
实现带文件、Commit 和行号来源的代码问答与项目级长期记忆。

实现 Native Tool 与 MCP 的统一 Capability Registry、隔离 Git Workspace、
幂等工具执行和安全审批，并建立 30 个任务的自动化评测集，对比单模型、
单 Agent 与多 Agent 在成功率、成本、延迟和安全性上的差异。
```

所有性能和提升数字必须使用实际评测结果填写。

---

## 35. 开始开发前检查清单

- [ ] 确认 Python、Node.js、Docker、PostgreSQL 和 Redis 环境；
- [ ] 确认模型与 Embedding Provider；
- [ ] 创建 Git 仓库；
- [ ] 确认第一版只支持 Python；
- [ ] 创建 benchmark_repo；
- [ ] 确认本地允许访问的 Repository Root；
- [ ] 确认测试执行的隔离级别；
- [ ] 创建阶段 0 Issue；
- [ ] 每个 Issue 包含验收标准；
- [ ] 第一阶段不提前实现多 Agent 和 MCP。

完成以上检查后，从 `RF-001` 开始实施。
