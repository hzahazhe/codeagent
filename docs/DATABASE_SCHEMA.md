# RepoForge 数据库字典（Database Schema & Field Reference）

> 本文档是 RepoForge 数据库的**完整字段说明手册**，面向初学者和需要快速查表的人。
> 读完你能回答：**系统有哪些表？每张表每个字段是什么意思？表之间怎么关联？**
>
> 配套文件：`schema.sql`（根目录，由 Alembic 迁移脚本生成的完整建表 SQL）。
>
> 数据来源：以下 4 个 ORM 模型文件（字段的权威定义）：
> - `packages/repoforge_core/src/repoforge_core/repositories/domain/models.py`
> - `packages/repoforge_core/src/repoforge_core/runs/orm_models.py`
> - `packages/repoforge_core/src/repoforge_core/memory/orm_models.py`
> - `packages/repoforge_core/src/repoforge_core/evaluations/orm_models.py`

---

## 目录

1. [总览：22 张表 + 5 大模块](#1-总览)
2. [ER 关系图（一张图看懂表怎么关联）](#2-er-关系图)
3. [全局公共约定](#3-全局公共约定)
4. [模块一：仓库与代码索引（6 张表）](#4-模块一仓库与代码索引)
5. [模块二：任务与执行（9 张表）](#5-模块二任务与执行)
6. [模块三：记忆系统（3 张表）](#6-模块三记忆系统)
7. [模块四：评测系统（4 张表）](#7-模块四评测系统)
8. [附录：常见枚举值](#8-附录常见枚举值)

---

## 1. 总览

RepoForge 共 **22 张表**，按业务领域分为 5 大模块：

| 模块 | 表 | 数量 | 一句话职责 |
|------|-----|------|-----------|
| 仓库与代码索引 | `repositories`、`repository_revisions`、`symbols`、`symbol_edges`、`code_chunks`、`files` | 6 | 存储"代码从哪来、被解析成什么" |
| 任务与执行 | `tasks`、`runs`、`background_tasks`、`node_executions`、`run_events`、`tool_calls`、`approvals`、`artifacts`、`outbox_messages` | 9 | 存储"用户要什么、Agent 怎么一步步做" |
| 记忆系统 | `memories`、`memory_candidates`、`memory_usage` | 3 | 存储"Agent 学到了什么" |
| 评测系统 | `evaluation_suites`、`evaluation_cases`、`evaluation_runs`、`evaluation_results` | 4 | 存储"怎么衡量 Agent 做得好不好" |
| 迁移元数据 | `alembic_version` | 1 | Alembic 自己记录"数据库升级到哪个版本" |

> 注：`alembic_version` 是 Alembic 工具自动维护的，业务代码不读写它，本文档不展开。

---

## 2. ER 关系图

```
┌──────────────────────────────────────────────────────────────────────────┐
│                           仓库与代码索引                                    │
│                                                                          │
│  repositories ────1:N────> repository_revisions                          │
│       │                          │ 1:N                                   │
│       │                          ├──────────> symbols                    │
│       │                          │               │ 1:N                   │
│       │                          │               ├────> symbol_edges     │
│       │                          ├──────────> code_chunks                │
│       │                          └──────────> files                      │
└──────────────────────────────────────────────────────────────────────────┘
                                        │
                                        │ (repository_id)
                                        ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                           任务与执行                                       │
│                                                                          │
│  tasks ────1:N────> runs ────1:N────> node_executions                    │
│                         │ 1:N                                            │
│                         ├────> run_events       (追加式审计)              │
│                         ├────> tool_calls                               │
│                         ├────> approvals                                 │
│                         ├────> artifacts                                 │
│                         ├────> background_tasks                          │
│                         └────> outbox_messages                           │
└──────────────────────────────────────────────────────────────────────────┘
                                        │
                                        │ (run_id)
              ┌──────────────────────────┴──────────────────────────┐
              ▼                                                      ▼
┌───────────────────────────────┐              ┌──────────────────────────────┐
│         记忆系统               │              │         评测系统              │
│                               │              │                              │
│  memory_candidates ──晋升──> memories                                     │
│       │                        │              │  evaluation_suites          │
│  memories ────1:N────> memory_usage            │       │ 1:N               │
│                               │              │       ├──> evaluation_cases │
│                               │              │              │ 1:N          │
│                               │              │  evaluation_runs ──> evaluation_results
└───────────────────────────────┘              │        (引用 runs.id 可选)   │
                                               └──────────────────────────────┘
```

**核心理解（一句话版）：**

1. 一个 **仓库（Repository）** 可以被**索引多次**，每次索引产生一个 **版本（Revision）**；每个版本下面挂着解析出来的 **符号（Symbol）**、**符号关系（SymbolEdge）**、**代码块（CodeChunk）** 和 **文件（File）**。
2. 用户提交一个 **任务（Task）**，系统为它执行一次或多次 **运行（Run）**；每次 Run 产生一串**事件（RunEvent）**、若干**工具调用（ToolCall）**、**审批（Approval）** 和 **产物（Artifact）**。
3. Run 结束后，有价值的经验从 **记忆候选（MemoryCandidate）** 晋升为**正式记忆（Memory）**，每次使用记录记在 **MemoryUsage** 里。
4. **评测（Evaluation）** 独立于业务：**套件（Suite）→ 用例（Case）→ 一次批量执行（Run）→ 每个用例的结果（Result）**。

---

## 3. 全局公共约定

这些约定适用于几乎所有表，理解它们能省下大量记忆成本。

### 3.1 公共字段（Mixin）

| Mixin | 字段 | 类型 | 说明 |
|-------|------|------|------|
| `OwnerMixin` | `owner_id` | UUID, NOT NULL, 有索引 | 资源所有者。单用户模式固定为 `00000000-...-0001`（`LOCAL_OWNER_ID`），将来接认证后换成当前登录用户 |
| `TimestampMixin` | `created_at` | timestamptz, NOT NULL | 创建时间（UTC） |
| `TimestampMixin` | `updated_at` | timestamptz, NOT NULL | 更新时间（UTC，`onupdate` 自动刷新） |

> **哪些表有 owner_id**：继承了 `OwnerMixin` 的表。`run_events`、`tool_calls`、`artifacts`、`outbox_messages`、`approvals`（仅 TimestampMixin）、`background_tasks`、`node_executions`、`files`、`symbols`、`symbol_edges`、`code_chunks` 等**没有** owner（它们是附属记录，靠外键归属到上级）。

### 3.2 主键：UUIDv7

- 所有表主键 `id` 都是 **UUID**（PostgreSQL `uuid` 类型），由 `new_uuid7()` 生成。
- **为什么用 UUIDv7 而不是 v4**：v7 的前 48 位是毫秒时间戳，插入时总是追加到 B-Tree 索引尾部，写入局部性好，按时间范围查询也能走主键。

### 3.3 时间：统一 UTC

- 所有 `timestamptz` 字段存 UTC 时间，展示时由前端转本地时区。
- 字段命名约定：`*_at` 后缀（如 `started_at`、`decided_at`、`expires_at`）。

### 3.4 JSON 字段：用 JSONB

- 所有半结构化数据（`constraints`、`budgets`、`payload`、`tags` 等）都用 PostgreSQL `JSONB`，支持高效查询和索引。

### 3.5 向量字段：pgvector

- `code_chunks.embedding` 和 `memories.embedding` 是 `vector(1536)` 类型，由 `pgvector` 扩展提供，用于语义检索（余弦相似度）。

---

## 4. 模块一：仓库与代码索引

### 4.1 `repositories` —— 仓库（聚合根）

代表一个被系统管理的 Git 仓库。注意：**存的是"注册信息"，不是代码本身**，代码仍在本地磁盘。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `owner_id` | UUID | 否 | 所有者（继承 OwnerMixin） |
| `name` | varchar(255) | 否 | 仓库名 |
| `source_path` | varchar(1024) | 否 | 本地 Git 仓库的**绝对路径**（系统只读，绝不修改） |
| `default_branch` | varchar(255) | 是 | 默认分支（如 `main`） |
| `status` | enum | 是 | 索引状态：`registered` / `indexing` / `indexed` / `index_failed` |
| `active_revision_id` | UUID | 是 | 当前生效的索引版本 ID（未索引时为 NULL） |
| `remote_url` | varchar(1024) | 是 | 远程仓库 URL（从 Git 读取） |
| `description` | text | 是 | 描述 |
| `language` | varchar(64) | 是 | 主要语言 |
| `created_at` / `updated_at` | timestamptz | 否 | 时间戳 |

### 4.2 `repository_revisions` —— 索引版本

一次完整的代码索引产生一个 Revision。**代码变了就新建版本，不覆盖旧版本**（因为可能有 Agent 正在用旧版本执行）。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `owner_id` | UUID | 否 | 所有者 |
| `repository_id` | UUID | 否 | 外键 → `repositories.id` |
| `commit_sha` | varchar(64) | 否 | Git commit SHA，标识索引的是哪版代码 |
| `parser_version` | varchar(32) | 否 | Tree-sitter 解析器版本（解析器变了需重索引） |
| `embedding_model` | varchar(128) | 否 | 向量模型名称（模型变了向量不可比较） |
| `embedding_dim` | integer | 否 | 向量维度（如 1536） |
| `file_count` / `symbol_count` / `chunk_count` | integer | 否 | 索引统计（文件数/符号数/块数） |
| `indexed_at` | timestamptz | 是 | 索引完成时间 |
| `created_at` / `updated_at` | timestamptz | 否 | 时间戳 |

**唯一约束**：`(repository_id, commit_sha, parser_version)` —— 同一份代码用同一版解析器只索引一次。

### 4.3 `symbols` —— 代码符号

代码中的标识符（函数名、类名等）的结构化记录。例如 `class UserService` 产生一个 CLASS 符号，`def get_user` 产生一个 METHOD 符号。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `revision_id` | UUID | 否 | 外键 → `repository_revisions.id` |
| `file_path` | varchar(1024) | 否 | 所在文件路径 |
| `kind` | enum | 否 | 符号类型：`function` / `method` / `class` / `variable` / `import` / `module` |
| `name` | varchar(255) | 否 | 符号名，如 `get_user` |
| `qualified_name` | varchar(1024) | 否 | 全限定名，如 `services.user.UserService.get_user` |
| `span` | text | 否 | JSON 格式的行列范围 `{"start_line":45,"end_line":50}` |
| `signature` | text | 是 | 函数签名（仅函数/方法） |
| `docstring` | text | 是 | 文档注释 |

### 4.4 `symbol_edges` —— 符号关系边

描述符号之间的引用关系，是轻量级"代码知识图谱"，用于检索时的结构召回。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `revision_id` | UUID | 否 | 外键 → `repository_revisions.id` |
| `source_symbol_id` | UUID | 否 | 外键 → `symbols.id`（源符号，即调用方） |
| `target_key` | varchar(1024) | 否 | 目标符号的全限定名（可能是外部依赖） |
| `edge_type` | enum | 否 | 关系类型：`defines` / `references` / `calls` / `inherits` / `imports` |

**唯一约束**：`(revision_id, source_symbol_id, target_key, edge_type)`。

### 4.5 `code_chunks` —— 代码检索块

代码的最小检索单元。一个函数可能被拆成多个 chunk，每个 chunk 带源代码文本 + 向量。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `revision_id` | UUID | 否 | 外键 → `repository_revisions.id` |
| `file_path` | varchar(1024) | 否 | 文件路径 |
| `symbol_id` | UUID | 是 | 外键 → `symbols.id`（关联的符号） |
| `chunk_type` | varchar(64) | 否 | 块类型：`function_body` / `class_definition` / `file_header` 等 |
| `text` | text | 否 | 源代码文本 |
| `token_count` | integer | 否 | 估算 token 数（用于上下文预算控制） |
| `embedding` | vector(1536) | 是 | 语义向量（用于余弦相似度检索） |
| `start_line` / `end_line` | integer | 否 | 源码起始/结束行号 |

### 4.6 `files` —— 文件记录

仓库中每个被索引的文件，用于增量索引判断。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `revision_id` | UUID | 否 | 外键 → `repository_revisions.id` |
| `path` | varchar(1024) | 否 | 文件路径 |
| `language` | varchar(64) | 是 | 文件语言 |
| `content_hash` | varchar(64) | 否 | SHA256 内容哈希（判断文件是否变化） |
| `size` | integer | 否 | 文件大小（字节） |
| `is_binary` | boolean | 否 | 是否二进制文件 |

**唯一约束**：`(revision_id, path)`。

---

## 5. 模块二：任务与执行

> **核心关系**：`Task 1:N Run 1:N {NodeExecution, RunEvent, ToolCall, Approval, Artifact}`。
> `RunEvent` 是追加式（append-only）审计记录，不可更新删除。

### 5.1 `tasks` —— 任务（最重要业务表）

用户提交的目标（"修复这个 Bug"、"回答这个问题"）。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `owner_id` | UUID | 否 | 所有者 |
| `repository_id` | UUID | 否 | 外键 → `repositories.id` |
| `task_type` | enum | 否 | 任务类型：`code_question` / `bug_fix` / `small_feature` |
| `title` | varchar(500) | 否 | 任务标题 |
| `request` | text | 否 | 任务详细描述（用户自然语言输入） |
| `constraints` | jsonb | 否 | 约束条件，如 `{"max_files_to_modify":3,"must_not_change":["config.py"]}` |
| `status` | enum | 否 | 任务状态：`open` / `in_progress` / `completed` / `cancelled` |
| `priority` | integer | 否 | 优先级（MVP 可选） |
| `created_at` / `updated_at` | timestamptz | 否 | 时间戳 |

### 5.2 `runs` —— 运行

一次任务执行。一个 Task 可以有多次 Run。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `owner_id` | UUID | 否 | 所有者 |
| `task_id` | UUID | 否 | 外键 → `tasks.id` |
| `graph_key` | varchar(128) | 否 | 使用的 AgentGraph 模板标识，如 `software_change_v1` |
| `graph_version` | varchar(32) | 否 | Graph 模板的不可变版本号 |
| `langgraph_thread_id` | varchar(255) | 否 | LangGraph checkpoint 的 thread ID（断点恢复用） |
| `status` | enum | 否 | Run 状态机：`queued` / `running` / `waiting_approval` / `paused` / `succeeded` / `failed` / `cancelled` |
| `mode` | varchar(64) | 否 | 执行模式（与任务类型对应） |
| `base_revision` | varchar(64) | 是 | 代码基准 commit（工作区 checkout 用） |
| `budgets` | jsonb | 否 | 预算配置 `{"max_model_tokens":120000,"max_tool_calls":80,"max_wall_time_seconds":1800}` |
| `usage` | jsonb | 否 | 实际用量 `{"tokens_used":45000,"tool_calls":25,"cost_usd":1.23}` |
| `error_message` | text | 是 | 失败时的错误信息 |
| `cancel_requested_at` | timestamptz | 是 | 用户请求取消的时间 |
| `version` | integer | 否 | 乐观锁版本号（并发控制） |
| `lease_owner` | varchar(128) | 是 | 当前持有租约的 Worker 标识（NULL=无租约） |
| `lease_expires_at` | timestamptz | 是 | 租约到期时间（UTC） |
| `created_at` / `updated_at` | timestamptz | 否 | 时间戳 |

> **租约（lease）**：见设计文档 §20.2。Run 由一个 Worker 持有短期租约，避免多 Worker 并发执行同一 Run。`lease_owner` + `lease_expires_at` 是第五轮新增字段（迁移 `0003_run_lease`）。

### 5.3 `background_tasks` —— Celery 任务投影

Celery 任务在数据库中的业务投影，让用户能查到"为什么我的 Run 没跑"。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `run_id` | UUID | 否 | 外键 → `runs.id` |
| `celery_task_id` | varchar(255) | 否 | Celery task ID（与 outbox id 相同，保证幂等） |
| `kind` | varchar(64) | 否 | 任务种类：`run_graph` / `index_repository` / `run_evaluation` / `maintenance` |
| `status` | enum | 否 | `pending` / `running` / `succeeded` / `failed` / `retrying` |
| `attempts` | integer | 否 | 已尝试次数 |
| `max_attempts` | integer | 否 | 最大重试次数 |
| `last_error` | text | 是 | 最近一次错误信息 |

### 5.4 `node_executions` —— 节点执行记录

Graph 中单个节点的执行记录。每次重试创建新 `attempt_no`，不覆盖旧记录。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `run_id` | UUID | 否 | 外键 → `runs.id` |
| `node_key` | varchar(128) | 否 | Graph 中的节点标识，如 `research_agent` |
| `node_label` | varchar(256) | 否 | 人类可读节点名，如 `研究 Agent` |
| `attempt_no` | integer | 否 | 节点重试次数（第几次尝试） |
| `status` | enum | 否 | `pending` / `ready` / `running` / `succeeded` / `failed` / `skipped` / `waiting` |
| `input_ref` | varchar(255) | 是 | 输入 artifact ID（大内容存 artifact） |
| `output_ref` | varchar(255) | 是 | 输出 artifact ID |
| `started_at` / `completed_at` | timestamptz | 是 | 开始/完成时间 |
| `duration_ms` | integer | 是 | 执行耗时（毫秒） |
| `token_usage` | integer | 是 | 消耗 token 数 |
| `error_message` | text | 是 | 失败错误信息 |

### 5.5 `run_events` —— 运行事件（追加式审计日志）

系统的"审计总线"。**append-only，不可更新删除**，SSE 客户端断线后按 `seq` 补读。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `run_id` | UUID | 否 | 外键 → `runs.id` |
| `seq` | bigint | 否 | 事件序号（Run 范围内单调递增） |
| `event_type` | varchar(128) | 否 | 事件类型，如 `node.started`、`tool.completed`、`approval.decided` |
| `payload` | jsonb | 否 | 事件数据（仅存元数据和小数据） |
| `visibility` | varchar(32) | 否 | `user`（用户可见）/ `system`（仅系统可见） |
| `schema_version` | integer | 否 | 事件 schema 版本 |
| `created_at` | timestamptz | 否 | 事件时间戳 |

**唯一约束**：`(run_id, seq)`。

### 5.6 `tool_calls` —— 工具调用审计记录

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `run_id` | UUID | 否 | 外键 → `runs.id` |
| `node_execution_id` | UUID | 是 | 外键 → `node_executions.id` |
| `tool_name` | varchar(255) | 否 | 被调用的工具名 |
| `risk` | varchar(32) | 否 | 风险等级：`read` / `write` / `execute` / `network` |
| `args_redacted` | jsonb | 否 | 脱敏后的参数（敏感信息已隐藏） |
| `status` | enum | 否 | `pending` / `running` / `succeeded` / `failed` / `rejected` |
| `result_summary` | text | 是 | 结果摘要（完整结果存 Artifact） |
| `duration_ms` | integer | 是 | 调用耗时 |
| `idempotency_key` | varchar(255) | 是 | 幂等键（防止重复执行） |
| `started_at` / `completed_at` | timestamptz | 是 | 开始/完成时间 |

### 5.7 `approvals` —— 审批记录

所有写操作都需人工审批。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `run_id` | UUID | 否 | 外键 → `runs.id` |
| `action_hash` | varchar(64) | 否（唯一） | 操作哈希（参数变了旧审批自动失效） |
| `action_description` | text | 否 | 人类可读的操作描述 |
| `risk_level` | varchar(32) | 否 | 风险等级 |
| `status` | enum | 否 | `pending` / `approved` / `rejected` / `expired` |
| `requested_by` | varchar(128) | 否 | 请求方（Agent 节点标识） |
| `decided_by` | varchar(128) | 是 | 决定方（用户标识） |
| `decision_reason` | text | 是 | 拒绝理由 |
| `scope_json` | jsonb | 是 | 审批范围（批准哪些文件/操作） |
| `decided_at` | timestamptz | 是 | 审批时间 |
| `expires_at` | timestamptz | 是 | 审批过期时间 |
| `created_at` / `updated_at` | timestamptz | 否 | 时间戳 |

### 5.8 `artifacts` —— 产物

Run 过程中生成的持久化文件。**数据库只存元数据和引用**，实际文件存在 `artifact_root/{run_id}/{artifact_id}`。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `run_id` | UUID | 否 | 外键 → `runs.id` |
| `artifact_type` | varchar(64) | 否 | 产物类型：`plan` / `patch` / `test_report` / `review_report` / `verifier_report` 等 |
| `uri` | varchar(1024) | 否 | 文件存储路径（相对 artifact_root） |
| `sha256` | varchar(64) | 否 | 文件内容哈希 |
| `size_bytes` | integer | 否 | 文件大小 |
| `metadata` | jsonb | 否 | 额外元数据（mime_type、encoding 等） |

> ⚠️ **字段名陷阱**：代码里这个属性叫 `attributes`，但**数据库列名是 `metadata`**（`mapped_column("metadata", JSONB)`）。因为 SQLAlchemy 的 `metadata` 是保留字，避免冲突。**查表时用 `metadata`，写代码时用 `attributes`**。

### 5.9 `outbox_messages` —— 事务发件箱

保证"Run 创建"和"Celery 任务发布"的原子性。先写库，再由 Outbox Relay 发布到 Celery。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `topic` | varchar(128) | 否（有索引） | 消息主题，如 `agent.run.requested` |
| `key` | varchar(255) | 否 | 业务幂等键（通常等于 run_id） |
| `payload` | jsonb | 否 | JSON 消息体 |
| `published_at` | timestamptz | 是 | 发布到 Celery 的时间（NULL=尚未发布） |
| `created_at` | timestamptz | 否 | 创建时间 |

---

## 6. 模块三：记忆系统

> **核心流程**：`Run 证据 → MemoryCandidate（候选）→ 校验/去重 → Memories（正式记忆）`。
> 模型**不能直接写正式记忆**，只能提交候选。

### 6.1 `memories` —— 正式记忆

经过验证和晋升的系统知识。采用**版本链**而非覆盖更新。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `owner_id` | UUID | 否 | 所有者 |
| `scope_type` | varchar(32) | 否 | 作用域类型：`user` / `project` / `repository` |
| `scope_id` | UUID | 否 | 作用域 ID |
| `repository_id` | UUID | 是 | 关联仓库 ID（仓库级记忆） |
| `memory_type` | enum | 否 | 记忆类型：`episodic` / `semantic` / `procedural` / `preference` |
| `status` | enum | 否 | `active` / `superseded` / `invalidated` / `deleted` |
| `title` | varchar(500) | 否 | 简短标题 |
| `content` | text | 否 | 记忆内容 |
| `normalized_key` | varchar(512) | 是 | 标准化键值（精确去重用） |
| `tags` | jsonb | 否 | 标签数组 |
| `embedding` | vector(1536) | 是 | 语义向量 |
| `embedding_model` | varchar(128) | 是 | 向量模型名 |
| `confidence` | float | 否 | 置信度（0-1） |
| `importance` | float | 否 | 重要度（0-1） |
| `evidence_count` | integer | 否 | 证据数量 |
| `positive_feedback` / `negative_feedback` | integer | 否 | 正/负反馈计数 |
| `valid_from_revision` / `valid_until_revision` | varchar(64) | 是 | revision 有效范围（代码事实记忆绑定） |
| `expires_at` | timestamptz | 是 | 过期时间 |
| `last_verified_at` | timestamptz | 是 | 最近验证时间 |
| `last_accessed_at` | timestamptz | 是 | 最近访问时间 |
| `access_count` | integer | 否 | 访问次数 |
| `supersedes_id` | UUID | 是 | 外键 → `memories.id`（被取代的旧版本） |
| `content_hash` | varchar(64) | 否 | 内容哈希 |
| `schema_version` | integer | 否 | schema 版本 |
| `created_by` | varchar(32) | 否 | 创建来源（默认 `system`） |
| `created_at` / `updated_at` | timestamptz | 否 | 时间戳 |
| `deleted_at` | timestamptz | 是 | 软删除时间 |

### 6.2 `memory_candidates` —— 记忆候选

模型提出的、尚未验证的知识。只有通过校验才能晋升为正式记忆。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `owner_id` | UUID | 否 | 所有者 |
| `run_id` | UUID | 否 | 外键 → `runs.id`（来源） |
| `node_execution_id` | UUID | 是 | 来源节点 |
| `scope_type` / `scope_id` | — | 否 | 作用域 |
| `repository_id` | UUID | 是 | 关联仓库 |
| `proposed_type` | enum | 否 | 提议的记忆类型 |
| `title` | varchar(500) | 否 | 标题 |
| `content` | text | 否 | 内容 |
| `normalized_key` | varchar(512) | 是 | 标准化键 |
| `confidence` | float | 否 | 置信度 |
| `extraction_reason` | text | 是 | 为什么模型认为该提取这条记忆 |
| `evidence_refs` | jsonb | 否 | 证据引用 `["artifact:uuid","event:seq"]` |
| `status` | enum | 否 | `proposed` / `validating` / `promoted` / `rejected` / `needs_human` |
| `duplicate_of` | UUID | 是 | 重复于哪条记忆 |
| `conflicts_with` | jsonb | 否 | 冲突的记忆 ID 列表 |
| `review_notes` | text | 是 | 审查备注 |
| `created_at` | timestamptz | 否 | 创建时间 |
| `decided_at` | timestamptz | 是 | 决定时间 |

### 6.3 `memory_usage` —— 记忆使用记录

追踪哪些记忆被检索、使用、反馈，用于评估记忆系统效果。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `memory_id` | UUID | 否 | 外键 → `memories.id` |
| `run_id` | UUID | 否 | 外键 → `runs.id` |
| `node_execution_id` | UUID | 是 | 来源节点 |
| `retrieval_rank` | integer | 是 | 检索排名（1-based） |
| `retrieval_score` | float | 是 | 检索分数 |
| `included_in_context` | boolean | 否 | 是否放入 Agent 上下文 |
| `cited_in_output` | boolean | 否 | Agent 是否在输出中引用 |
| `usefulness_feedback` | integer | 是 | 用户有用性反馈（-1/0/1） |
| `created_at` | timestamptz | 否 | 创建时间 |

---

## 7. 模块四：评测系统

> **核心关系**：`EvaluationSuite 1:N EvaluationCase 1:N EvaluationResult`，`EvaluationRun` 是一次批量执行。

### 7.1 `evaluation_suites` —— 评测套件

一组相关的测试用例，如 "Python Bug Fix 基础集"。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `owner_id` | UUID | 否 | 所有者 |
| `name` | varchar(255) | 否 | 套件名 |
| `description` | text | 是 | 描述 |
| `metrics` | jsonb | 否 | 关注的核心指标 `["pass_rate","token_efficiency"]` |
| `case_count` | integer | 否 | 用例数量（冗余，便于列表展示） |
| `created_at` / `updated_at` | timestamptz | 否 | 时间戳 |

### 7.2 `evaluation_cases` —— 评测用例

单个可重复执行的测试场景。

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `suite_id` | UUID | 否 | 外键 → `evaluation_suites.id` |
| `name` | varchar(255) | 否 | 用例名，如 `Fix negative amount bug` |
| `task_type` | varchar(64) | 否 | 任务类型 |
| `task_request` | text | 否 | 模拟用户输入的任务描述 |
| `golden_standard` | jsonb | 否 | 期望输出标准（自动评分用）`{"required_files_changed":["order.py"]}` |
| `constraints` | jsonb | 否 | 约束条件 |
| `expected_verdict` | varchar(32) | 是 | 期望 `pass` / `fail` |
| `order` | integer | 否 | 排序 |

### 7.3 `evaluation_runs` —— 评测批量执行

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `suite_id` | UUID | 否 | 外键 → `evaluation_suites.id` |
| `graph_version` | varchar(64) | 否 | 被评测的 Graph 版本 |
| `prompt_version` | varchar(64) | 否 | 被评测的 Prompt 版本 |
| `status` | enum | 否 | `pending` / `running` / `completed` / `failed` |
| `summary` | jsonb | 否 | 汇总结果 `{"total":20,"passed":18,"pass_rate":0.9}` |
| `started_at` / `completed_at` | timestamptz | 是 | 开始/完成时间 |
| `created_at` | timestamptz | 否 | 创建时间 |

### 7.4 `evaluation_results` —— 单个用例结果

| 字段 | 类型 | 可空 | 说明 |
|------|------|------|------|
| `id` | UUID | 否 | 主键 |
| `eval_run_id` | UUID | 否 | 外键 → `evaluation_runs.id` |
| `case_id` | UUID | 否 | 外键 → `evaluation_cases.id` |
| `passed` | boolean | 否 | 是否通过 |
| `verdict` | varchar(32) | 否 | `pass` / `fail` / `error` |
| `score` | float | 否 | 评分（0-1） |
| `details` | jsonb | 否 | 详细数据 `{"checks":[...],"missing_evidence":[...]}` |
| `usage` | jsonb | 否 | 资源用量 |
| `error_message` | text | 是 | 执行错误 |
| `run_id` | UUID | 是 | 外键 → `runs.id`（评测触发的实际执行） |
| `created_at` | timestamptz | 否 | 创建时间 |

---

## 8. 附录：常见枚举值

### 8.1 仓库相关

| 枚举 | 值 |
|------|-----|
| `repository_status` | `registered`、`indexing`、`indexed`、`index_failed` |
| `symbol kind` | `function`、`method`、`class`、`variable`、`import`、`module` |
| `edge_type` | `defines`、`references`、`calls`、`inherits`、`imports` |

### 8.2 任务与执行

| 枚举 | 值 |
|------|-----|
| `task_type` | `code_question`、`bug_fix`、`small_feature` |
| `task status` | `open`、`in_progress`、`completed`、`cancelled` |
| `run status` | `queued`、`running`、`waiting_approval`、`paused`、`succeeded`、`failed`、`cancelled` |
| `node status` | `pending`、`ready`、`running`、`succeeded`、`failed`、`skipped`、`waiting` |
| `tool_call status` | `pending`、`running`、`succeeded`、`failed`、`rejected` |
| `approval status` | `pending`、`approved`、`rejected`、`expired` |
| `background_task status` | `pending`、`running`、`succeeded`、`failed`、`retrying` |
| `tool risk` | `read`、`write`、`execute`、`network` |

### 8.3 记忆系统

| 枚举 | 值 |
|------|-----|
| `memory_type` | `episodic`、`semantic`、`procedural`、`preference` |
| `memory status` | `active`、`superseded`、`invalidated`、`deleted` |
| `candidate status` | `proposed`、`validating`、`promoted`、`rejected`、`needs_human` |
| `scope_type` | `user`、`project`、`repository` |

### 8.4 评测系统

| 枚举 | 值 |
|------|-----|
| `evaluation_run status` | `pending`、`running`、`completed`、`failed` |
| `verdict` | `pass`、`fail`、`error` |

### 8.5 枚举与生产索引对齐说明（迁移 `0001`–`0004`）

- **ORM 枚举严格对齐**：全部 15 个 PostgreSQL 原生枚举列统一由 `orm_base.pg_enum(enum_cls, name)` 构造，显式绑定蛇形类型名与小写 `.value`，确保与 `0001_initial.py` DDL 100% 一致。
- **高频查询性能索引（`0004_performance_indexes`）**：
  - `ix_outbox_messages_unpublished`：`outbox_messages (created_at ASC) WHERE published_at IS NULL` 部分索引，优化每 2 秒 Outbox Relay 轮询；
  - `ix_memories_fts`：`memories` 的 `GIN (to_tsvector('simple', title || ' ' || content))` 表达式索引（配合代码侧 `literal_column("'simple'")` 字面量命中索引）；
  - `ix_memories_embedding_hnsw`：`memories` 余弦距离 HNSW 向量索引；
  - `ix_memories_owner_norm_key`：`memories (owner_id, normalized_key) WHERE normalized_key IS NOT NULL` 加速精确去重与版本演化查询；
  - `ix_code_chunks_symbol_id`：`code_chunks (symbol_id) WHERE symbol_id IS NOT NULL` 加速符号批量反查代码块；
  - `ix_runs_task_created` / `ix_runs_status_created`：`runs` 列表页倒序分页复合索引。

---

## 附：如何更新这份文档

数据库结构由 **Alembic 迁移**（`migrations/versions/`）和 **ORM 模型**（4 个 `models.py`/`orm_models.py` 文件）定义。

- **改了 ORM 模型** → 生成迁移：`uv run alembic revision --autogenerate -m "描述"`
- **重新生成 schema.sql**：`uv run alembic upgrade head --sql > schema.sql`
- **本文档需同步更新**：改了字段或索引，记得回头改这里的表格。

---

_最后更新：2026-12-19，覆盖 22 张表与完整迁移链 `0001_initial` → `0002_indexes` → `0003_run_lease` → `0004_performance_indexes`（与根目录 `schema.sql` 完全同步）。_
