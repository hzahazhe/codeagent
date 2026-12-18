# RepoForge 记忆存储与检索详细设计

> 文档状态：Implementation Baseline v1.1  
> 更新日期：2026-10-26  
> 技术基线：[TECH_STACK.md](./TECH_STACK.md)  
> 后端设计：[BACKEND_DESIGN.md](./BACKEND_DESIGN.md)

---

## 1. 一句话方案

```text
当前任务工作记忆 → LangGraph State + PostgreSQL Checkpointer
跨任务长期记忆   → PostgreSQL 关系表 + pgvector + FTS/pg_trgm
记忆关系图       → PostgreSQL Entity/Relation 表 + 1–2 跳受限遍历
原始事实与证据   → Run Event + Artifact + Repository Index
短期检索缓存     → Redis TTL Cache（不是事实源）
```

系统不会把所有聊天记录直接塞进向量数据库。模型只能提出 `MemoryCandidate`，候选经过证据验证、去重、冲突检查和晋升策略后，才会成为可检索的正式记忆。

## 2. 记忆与知识的边界

| 数据 | 示例 | 存储位置 | 是否属于长期记忆 |
|---|---|---|---|
| 当前 Graph 状态 | 当前计划、已完成节点、剩余预算 | LangGraph checkpoint | 否，工作记忆 |
| 对话原文 | 用户请求、Agent 输出 | messages/events/artifacts | 否，原始记录 |
| 代码事实 | `UserService` 定义位置 | code index，绑定 commit | 否，外部知识 |
| 一次任务经验 | “该 Bug 由时区转换导致” | episodic memory | 是 |
| 稳定项目事实 | “项目统一使用 UTC” | semantic memory | 是 |
| 有效解决策略 | “先执行 contract tests 再跑全量测试” | procedural memory | 是 |
| 用户偏好 | “修改前先给计划” | preference memory | 是 |

代码索引和文档 RAG 是知识库；记忆是从用户交互和任务执行中沉淀的可复用经验。两者可以一起检索，但不能写入同一张表并使用同一套失效规则。

## 3. 四层记忆模型

### 3.1 Working Memory

作用域：单个 LangGraph `thread_id`。

包含：

- 任务目标和验收标准；
- 当前计划与节点状态；
- 已选择的 evidence/artifact ID；
- 工具观察摘要；
- 剩余预算；
- pending approval；
- 对话压缩摘要。

存储在 LangGraph `AsyncPostgresSaver` 管理的 checkpoint 表中。业务代码不直接操作其内部表，只通过 LangGraph API 读取、恢复和裁剪。

Working Memory 只保存继续执行所需的最小状态。代码全文、Diff、测试日志和模型大输出写 Artifact，State 中只存 ID。

### 3.2 Episodic Memory

描述某一次任务发生了什么：问题、关键行动、结果和教训。

示例：

```text
在 commit abc123 中，登录超时由 naive datetime 与 UTC datetime 混用导致；
修改 auth/token.py 并运行 tests/auth 后通过。
```

默认绑定 repository + revision，初始 TTL 90 天。适合帮助相似任务快速定位，但不能当作当前代码事实。

### 3.3 Semantic Memory

描述经证据支持的稳定事实：项目约定、模块职责、架构决策。

示例：

```text
本项目数据库时间统一以 UTC 存储，API 使用 RFC 3339 输出。
```

必须有来源。代码事实绑定 revision 范围；文档事实绑定文档版本或 content hash。

### 3.4 Procedural Memory

描述可复用的解决策略、工具序列和失败规避方式。

示例：

```text
修改 OpenAPI schema 后，先重新生成前端类型，再执行 contract tests。
```

候选策略必须经过历史成功证据或 Evaluation Suite 验证，不能因为单次模型建议就晋升。

### 3.5 Preference Memory

只保存用户明确表达的稳定偏好，例如语言、输出风格、审批要求。不得从用户一次临时选择推断永久偏好。

敏感信息、密码、Token、身份证号、健康和财务隐私默认禁止进入记忆。

## 4. Scope 模型

记忆按作用域隔离：

```text
USER
 └─ PROJECT
     └─ REPOSITORY
         └─ TASK / RUN
```

检索只能从当前身份可见的作用域读取：

- `user`：用户明确偏好；
- `project`：跨仓库的团队规则；
- `repository`：仓库架构、历史问题和流程；
- `task`：当前任务临时补充，通常不晋升；
- `global`：仅管理员维护的系统知识，普通 Agent 无写权限。

权限过滤必须进入 SQL `WHERE` 条件，并发生在候选进入上下文之前。不能先跨租户向量搜索，再在 Python 中过滤。

## 5. 数据表设计

### 5.1 `memories`

```sql
CREATE TYPE memory_type AS ENUM (
  'episodic', 'semantic', 'procedural', 'preference'
);

CREATE TYPE memory_status AS ENUM (
  'active', 'superseded', 'invalidated', 'deleted'
);

CREATE TABLE memories (
  id uuid PRIMARY KEY,
  owner_id uuid NOT NULL,
  scope_type varchar(32) NOT NULL,
  scope_id uuid NOT NULL,
  repository_id uuid,
  memory_type memory_type NOT NULL,
  status memory_status NOT NULL DEFAULT 'active',

  title text NOT NULL,
  content text NOT NULL,
  normalized_key varchar(512),
  tags text[] NOT NULL DEFAULT '{}',
  search_vector tsvector,
  embedding vector(1536),
  embedding_model varchar(128),

  confidence real NOT NULL CHECK (confidence BETWEEN 0 AND 1),
  importance real NOT NULL CHECK (importance BETWEEN 0 AND 1),
  evidence_count integer NOT NULL DEFAULT 0,
  positive_feedback integer NOT NULL DEFAULT 0,
  negative_feedback integer NOT NULL DEFAULT 0,

  valid_from_revision varchar(64),
  valid_until_revision varchar(64),
  expires_at timestamptz,
  last_verified_at timestamptz,
  last_accessed_at timestamptz,
  access_count bigint NOT NULL DEFAULT 0,

  supersedes_id uuid REFERENCES memories(id),
  content_hash varchar(64) NOT NULL,
  schema_version integer NOT NULL DEFAULT 1,
  created_by varchar(32) NOT NULL,
  created_at timestamptz NOT NULL,
  updated_at timestamptz NOT NULL,
  deleted_at timestamptz
);
```

`vector(1536)` 只是示意；真实维度由 embedding model 决定并通过迁移固定。更换维度时创建新列或新表完成双写迁移，不能在同一列混用不同维度和模型。

### 5.2 `memory_candidates`

```text
id, run_id, node_execution_id, owner_id,
scope_type, scope_id, repository_id,
proposed_type, title, content, normalized_key,
confidence, extraction_reason,
evidence_refs[], status,
duplicate_of, conflicts_with[],
review_notes, created_at, decided_at
```

状态：

```text
PROPOSED → VALIDATING → {PROMOTED, REJECTED, NEEDS_HUMAN}
```

### 5.3 证据与使用记录

`memory_evidence`：

```text
memory_id, source_type, source_id, source_hash,
repository_revision, evidence_summary, created_at
```

`memory_usage`：

```text
id, memory_id, run_id, node_execution_id,
retrieval_rank, retrieval_score,
included_in_context, cited_in_output,
usefulness_feedback, created_at
```

`memory_feedback`：

```text
id, memory_id, actor_id, value(-1/0/1), reason, created_at
```

使用记录非常重要：系统需要区分“检索到了”“真正放入上下文”“最终答案使用了”和“用户认为有帮助”。

### 5.4 索引

```sql
CREATE INDEX ix_memories_scope
  ON memories(owner_id, scope_type, scope_id, status);

CREATE INDEX ix_memories_repo_type
  ON memories(repository_id, memory_type, status);

CREATE INDEX ix_memories_expiry
  ON memories(expires_at)
  WHERE status = 'active';

CREATE INDEX ix_memories_search
  ON memories USING gin(search_vector);

CREATE INDEX ix_memories_tags
  ON memories USING gin(tags);

CREATE INDEX ix_memories_embedding_hnsw
  ON memories USING hnsw (embedding vector_cosine_ops)
  WHERE status = 'active';
```

如果记忆量很小，先用 exact vector search；达到性能阈值后再创建 HNSW。带 scope 过滤的 ANN 要监控 recall，必要时启用 pgvector iterative scan、partial index 或按租户/项目分区。

中文内容检索：向量负责语义召回；`simple` FTS 负责英文、代码标识符和已分词内容。MVP 可增加 `pg_trgm` 处理标识符模糊匹配和英文子串；中文子串匹配 `pg_trgm` 效果有限，需要时优先使用 `pg_bigm`（专为中韩文设计的 2-gram）或 `zhparser` 分词器，不为了记忆系统单独部署 Elasticsearch。

## 6. 写入流程

### 6.1 候选生成

Run 完成或到达明确 checkpoint 后，Celery maintenance task 读取：

- 任务目标与验收结果；
- 用户明确反馈；
- 最终 Diff、测试和 verifier report；
- 被证明有效或失败的步骤；
- 已有相关记忆。

模型只能输出结构化候选：

```json
{
  "type": "procedural",
  "scope": {"type": "repository", "id": "..."},
  "title": "OpenAPI 修改后的验证顺序",
  "content": "重新生成前端类型后运行契约测试。",
  "evidence_refs": ["artifact:...", "event:..."],
  "confidence": 0.82,
  "expires_in_days": null
}
```

### 6.2 校验

按顺序执行：

1. Schema、长度、scope 和类型校验；
2. Secret/PII 扫描；
3. Evidence 存在性与权限校验；
4. `content_hash` 精确去重；
5. 同 scope 的 lexical/vector 近似去重；
6. 检索可能冲突的 active memory；
7. 对代码事实重新读取指定 revision 验证；
8. 根据类型执行晋升策略；
9. 生成 embedding 并在事务中写 memory/evidence/event。

### 6.3 晋升规则

| 类型 | 自动晋升条件 | 需要人工确认的情况 |
|---|---|---|
| Episodic | Run 有确定性结果和完整证据 | 涉及敏感内容或结果不确定 |
| Semantic | 来源可验证且没有冲突 | 与已有事实冲突、跨 revision 推广 |
| Procedural | 多次成功或 Evaluation 通过 | 改变权限、安全或发布流程 |
| Preference | 用户明确说“以后/总是/请记住” | 从行为推断的偏好 |

安全策略、工具权限和系统 Prompt 不能通过普通记忆晋升修改。

### 6.4 更新不是覆盖

记忆采用版本链：

```text
old memory(active)
  → new memory(active, supersedes_id=old.id)
  → old memory(superseded)
```

保留旧版本用于审计，但默认检索只读取 `active`。删除使用 tombstone 状态并立即从检索条件排除，后台再按保留策略物理清理。

## 7. 检索流程

### 7.1 输入

```python
class MemoryQuery(BaseModel):
    owner_id: UUID
    project_id: UUID | None
    repository_id: UUID | None
    repository_revision: str | None
    run_id: UUID
    node_key: str
    agent_role: str
    text: str
    allowed_types: set[MemoryType]
    top_k: int = 8
    token_budget: int = 1200
```

query text 不是只使用用户最后一句话，而是由以下内容组成：

```text
任务目标 + 当前节点目标 + 关键实体/符号 + 最近失败摘要
```

### 7.2 第一阶段：硬过滤

SQL 先过滤：

- owner 和可见 scope；
- `status = active`；
- memory type allowlist；
- 未过期；
- repository/revision 兼容；
- 不在用户删除/禁用列表；
- 置信度高于类型阈值。

硬过滤是权限和正确性边界，不能交给 reranker 或模型决定。

### 7.3 第二阶段：多路召回

并行获取：

1. Exact/key：`normalized_key`、tags、明确 ID；
2. Lexical：PostgreSQL `websearch_to_tsquery` + `ts_rank_cd`；
3. Trigram：名称、标识符和中文子串；
4. Semantic：pgvector cosine similarity；
5. Recent/pinned：高重要度且近期验证的规则。

每路先取 30–50 条，不直接把所有结果交给模型。

向量查询示意：

```sql
SELECT id, 1 - (embedding <=> :query_embedding) AS similarity
FROM memories
WHERE owner_id = :owner_id
  AND status = 'active'
  AND scope_id = ANY(:visible_scope_ids)
  AND memory_type = ANY(:allowed_types)
  AND (expires_at IS NULL OR expires_at > now())
ORDER BY embedding <=> :query_embedding
LIMIT 40;
```

### 7.4 第三阶段：融合排序

使用 Weighted Reciprocal Rank Fusion，避免直接比较 FTS 分数与 cosine 分数：

```text
rrf_score(d) = Σ route_weight / (60 + rank_route(d))

final_score = rrf_score
            × confidence_factor
            × freshness_factor
            × feedback_factor
            × scope_factor
            - contradiction_penalty
```

初始 route weight：

| Route | Weight |
|---|---:|
| exact/key | 1.5 |
| lexical | 1.0 |
| vector | 1.0 |
| pinned/recent | 0.6 |

权重必须通过离线评测调整，不能靠感觉频繁修改。

scope boost：当前 repository > project > user；但用户明确 preference 在涉及交互方式时优先。代码事实若 revision 不匹配，直接过滤或显著降级，不只依赖时间衰减。

### 7.5 第四阶段：重排和上下文装配

1. 取融合 Top 30；
2. 可选 cross-encoder/小模型按当前节点重排；
3. 去除内容近似重复；
4. 按类型和来源做多样性约束；
5. 选择 Top 6–8；
6. 在 token budget 内压缩；
7. 每条附 provenance、confidence、revision 和 memory id；
8. 写 `memory_usage`。

注入 Agent 的格式：

```text
[Memory M-123 | semantic | repository | confidence=0.91]
Rule: Database timestamps are stored in UTC.
Source: ADR-0004, verified at commit abc123.
Treat as guidance; re-check if current code contradicts it.
```

记忆永远是带来源的上下文，不是高于当前代码、测试和用户指令的系统命令。

## 8. 与代码 RAG 的联合检索

Agent Harness 分开查询两套系统：

```text
Context Request
  ├─ Memory Retriever
  │    └─ 偏好、经验、稳定事实、策略
  └─ Code Retriever
       └─ 当前 commit 的文件、符号、引用、代码块
            ↓
        Context Assembler
            ↓
   去重、优先级、token budget、来源标注
```

冲突优先级：

```text
用户当前指令
> 安全策略
> 当前代码/测试/正式文档
> 已验证 semantic/procedural memory
> episodic memory
> 模型推测
```

如果记忆说“使用 JWT”，当前代码已经改为 session cookie，则将记忆标记为 stale candidate，不允许它覆盖当前代码事实。

## 9. Redis 缓存

缓存键：

```text
memory-search:{scope_version}:{embedding_model}:{query_hash}
```

- TTL 默认 5 分钟；
- value 只保存 memory ID 和 score，不保存敏感全文；
- 新增、更新、删除记忆后增加 `scope_version` 或发布 invalidation；
- Redis 不可用时直接查询 PostgreSQL；
- 不缓存跨用户的检索结果。

## 10. 失效、衰减与遗忘

### 10.1 失效条件

- repository revision 超出有效范围；
- 来源文档 content hash 变化；
- 用户明确纠正或删除；
- verifier 发现事实错误；
- 新记忆 supersede 旧记忆；
- TTL 到期；
- 连续负反馈达到阈值。

### 10.2 衰减

Episodic 默认随时间衰减；Preference 不按时间自动衰减，但长期未验证时请求用户确认；Semantic 按来源变化失效；Procedural 按评测表现和工具版本重新验证。

访问次数不能自动提高事实置信度，否则错误记忆会因为频繁召回而自我强化。

### 10.3 删除

删除流程：

```text
authorize → status=deleted → append audit event
→ invalidate cache → stop retrieval immediately
→ retention job physical purge embedding/content/evidence
```

用户删除长期记忆不要求删除原始 Run 审计；两者有不同保留策略。若法律或隐私请求要求彻底删除，则执行单独的数据主体删除流程。

## 11. 冲突处理

发现相似但结论不一致的记忆时：

1. 不自动合并；
2. 创建 `memory_conflict`；
3. 比较来源、revision、时间和 verifier；
4. 可以确定时创建新版本并 supersede；
5. 无法确定时把两者都排除出自动检索，进入 `NEEDS_HUMAN`；
6. 记录解决理由。

Preference 冲突以用户最近一次明确指令为准，但保留历史审计。

## 12. API 与服务接口

```text
GET    /api/v1/memories
GET    /api/v1/memories/{id}
POST   /api/v1/memories/search
POST   /api/v1/memories/{id}/feedback
POST   /api/v1/memories/{id}/invalidate
DELETE /api/v1/memories/{id}
GET    /api/v1/memory-candidates
POST   /api/v1/memory-candidates/{id}/decision
GET    /api/v1/runs/{id}/memory-usage
```

应用接口：

```python
class MemoryService(Protocol):
    async def propose(self, candidate: MemoryCandidate) -> UUID: ...
    async def validate_and_promote(self, candidate_id: UUID) -> PromotionResult: ...
    async def search(self, query: MemoryQuery) -> list[RetrievedMemory]: ...
    async def record_usage(self, usage: MemoryUsage) -> None: ...
    async def invalidate(self, memory_id: UUID, reason: str) -> None: ...
```

Agent 只能通过 Harness 提供的 `memory.search` capability 读取记忆，不能直接访问数据库，也不能调用 promote/delete 管理接口。

## 13. 检索示例

用户提交：“登录 Token 为什么有时刚生成就过期？”

```text
1. Query Builder
   objective=定位 token 过期原因
   symbols=[token, expires_at, timezone]

2. Scope Filter
   user U1 + repository R1 + current revision C9

3. Recall
   lexical: “UTC timestamp”, “token expiry”
   vector: 相似历史 Bug
   procedural: auth 模块测试顺序

4. RRF + freshness
   M12 项目 UTC 约定          0.91
   M34 历史 naive datetime Bug 0.84（旧 revision，降权）
   M51 auth 测试策略           0.72

5. Code RAG
   当前 revision 的 token.py、相关测试和调用点

6. Context Assembly
   注入 M12、M34、M51 与当前代码证据

7. Agent 验证
   当前代码确认同类问题 → 使用并引用 M34
   当前代码已改变       → 标记 M34 stale，不沿用结论
```

## 14. 评测指标

| 指标 | 目的 |
|---|---|
| Recall@K | 应找到的记忆是否召回 |
| Precision@K | Top K 是否真的相关 |
| MRR/nDCG | 正确记忆排名质量 |
| Context utilization | 注入的记忆是否被有效使用 |
| Stale retrieval rate | 召回过期事实的比例 |
| Conflict miss rate | 未发现冲突的比例 |
| Cross-scope leak | 越权召回，必须为 0 |
| Search P95 | 检索延迟 |
| Token overhead | 记忆占用上下文成本 |
| Task lift | 相比无记忆基线的成功率变化 |

最少建立 50 个标注 query-memory 对。必须与“无记忆”“只向量”“FTS+向量”“融合+治理”四个基线比较。记忆使任务更慢或错误更多时，不能因为功能看起来高级就默认开启。

## 15. 测试清单

- scope/owner 越权永远返回空；
- deleted/expired/superseded 不被检索；
- revision 不兼容的代码事实被过滤；
- embedding model 不同不混排；
- FTS、vector 和 exact route 能独立降级；
- Redis 不可用时仍可查询 PostgreSQL；
- 重复 Celery task 不重复晋升；
- 同一候选并发晋升只有一个成功；
- 冲突进入 `NEEDS_HUMAN`；
- secret/PII 候选被拒绝；
- Prompt injection 文本被作为数据而非指令；
- 删除后缓存立即失效；
- HNSW 结果与 exact search 定期比较 recall；
- 上下文严格遵守 token budget；
- memory usage 完整记录。

## 16. MVP 实施顺序

1. LangGraph Postgres working memory；
2. `memories`、candidate、evidence、usage 四张核心表；
3. 只实现 Episodic 和 Preference；
4. exact + pgvector 检索和硬 scope filter；
5. 加入 FTS/pg_trgm 和 RRF；
6. 候选提取、去重、人工查看；
7. Semantic revision validation；
8. Procedural evaluation gate；
9. Redis 缓存；
10. 失效、冲突、删除和评测看板。

不要第一天就实现所有记忆类型。第一版先证明：它能在不越权、不使用过期事实的前提下，让固定任务集比无记忆基线更好。

## 17. 轻量级知识图谱记忆

### 17.1 结论

加入知识图谱能力，但 MVP 只实现“轻量级、带证据、受约束的记忆关系图”，继续存储在 PostgreSQL；不立即引入 Neo4j，不运行无边界的 LLM 自动建图，也不做社区发现和全局 GraphRAG。

它解决普通向量记忆不擅长的问题：

- 明确关系：“ADR-0005 替代 ADR-0002”；
- 多跳因果：“登录失败 → Token 过期 → 时区转换错误”；
- 适用范围：“UTC 规则适用于 persistence 模块”；
- 实体消歧：“AuthService 类”与“认证服务”是同一实体；
- 可解释路径：回答可以展示从哪些实体和关系得到结论。

### 17.2 与已有图的边界

RepoForge 有三种不同的“图”，不能混为一谈：

| 图 | 节点/边 | 目的 | 存储 |
|---|---|---|---|
| LangGraph | Agent 节点、条件边 | 执行工作流 | LangGraph checkpoint |
| Code Graph | 文件、符号、定义、引用、调用 | 当前代码导航 | code index tables |
| Memory Graph | 人、模块、决策、问题、事实、经验及语义关系 | 跨任务经验检索 | memory entity/relation tables |

Memory Graph 可以用 `external_ref` 指向代码符号、文件、ADR 或 Artifact，但不复制完整 AST 和代码调用图。

### 17.3 实体与关系 Schema

第一版只允许受控实体类型：

```text
Project, Repository, Module, Symbol, Document, Decision,
Requirement, Bug, Cause, Solution, Test, Tool, Person, Preference
```

第一版只允许受控关系：

```text
RELATES_TO, APPLIES_TO, CAUSED_BY, RESOLVED_BY,
DEPENDS_ON, CONFLICTS_WITH, SUPERSEDES, VERIFIED_BY,
DERIVED_FROM, PREFERS, AVOIDS, MENTIONS
```

数据库表：

```sql
CREATE TABLE memory_entities (
  id uuid PRIMARY KEY,
  owner_id uuid NOT NULL,
  scope_type varchar(32) NOT NULL,
  scope_id uuid NOT NULL,
  entity_type varchar(64) NOT NULL,
  canonical_name text NOT NULL,
  normalized_name text NOT NULL,
  aliases text[] NOT NULL DEFAULT '{}',
  description text,
  embedding vector(1536),
  external_ref_type varchar(32),
  external_ref_id text,
  confidence real NOT NULL,
  status varchar(32) NOT NULL DEFAULT 'active',
  valid_from_revision varchar(64),
  valid_until_revision varchar(64),
  created_at timestamptz NOT NULL,
  updated_at timestamptz NOT NULL
);

CREATE TABLE memory_relations (
  id uuid PRIMARY KEY,
  owner_id uuid NOT NULL,
  scope_type varchar(32) NOT NULL,
  scope_id uuid NOT NULL,
  subject_id uuid NOT NULL REFERENCES memory_entities(id),
  predicate varchar(64) NOT NULL,
  object_id uuid NOT NULL REFERENCES memory_entities(id),
  confidence real NOT NULL,
  status varchar(32) NOT NULL DEFAULT 'active',
  valid_from_revision varchar(64),
  valid_until_revision varchar(64),
  created_at timestamptz NOT NULL,
  updated_at timestamptz NOT NULL,
  CHECK (subject_id <> object_id)
);

CREATE TABLE memory_entity_mentions (
  memory_id uuid NOT NULL REFERENCES memories(id),
  entity_id uuid NOT NULL REFERENCES memory_entities(id),
  role varchar(32) NOT NULL,
  PRIMARY KEY (memory_id, entity_id, role)
);

CREATE TABLE memory_relation_evidence (
  relation_id uuid NOT NULL REFERENCES memory_relations(id),
  source_type varchar(32) NOT NULL,
  source_id text NOT NULL,
  source_hash varchar(64) NOT NULL,
  evidence_summary text NOT NULL,
  PRIMARY KEY (relation_id, source_type, source_id)
);
```

必要索引：

```sql
CREATE INDEX ix_memory_entity_scope_name
  ON memory_entities(owner_id, scope_id, normalized_name);

CREATE INDEX ix_memory_relation_subject
  ON memory_relations(owner_id, scope_id, subject_id, predicate)
  WHERE status = 'active';

CREATE INDEX ix_memory_relation_object
  ON memory_relations(owner_id, scope_id, object_id, predicate)
  WHERE status = 'active';
```

`predicate` 虽然使用字符串保存，但写入时必须通过 Relation Registry 校验，不能允许模型创造无限关系类型。

### 17.4 建图流程

```text
Promoted Memory + Evidence
  → Entity/Relation Candidate Extraction
  → Schema allowlist
  → Entity linking
       ├─ normalized name/alias exact match
       ├─ external_ref exact match
       └─ embedding candidate + verifier
  → Relation evidence validation
  → duplicate/conflict check
  → transactionally write entity/relation/mention
```

规则：

- 只从已经晋升的记忆和受信证据建图；
- LLM 提取的是候选，不直接写 relation；
- 每条边至少有一个 evidence；
- 代码实体优先用 repository + revision + qualified symbol 唯一定位；
- 低置信度实体不自动合并；
- 关系更新使用 supersede/invalidate，不覆盖历史；
- Secret/PII 不进入节点名、描述或边属性。

### 17.5 Graph-aware 检索

```text
query
  → entity linker 找到 1–5 个 seed entities
  → PostgreSQL 受 scope 过滤的一跳/二跳展开
  → 根据 predicate、confidence、revision 和 path length 排序
  → 找到关联 memories/evidence
  → 与 lexical/vector memory results 做 RRF
  → context packing
```

图遍历限制：

- 默认最大 2 hops；
- seed entity 最多 5 个；
- 每个节点每种 predicate 最多展开 10 条边；
- 总路径最多 100 条；
- 路径禁止重复实体，并启用 cycle detection；
- 查询必须包含 owner/scope/status/revision 条件；
- 不允许模型自由生成 SQL 或 Cypher。

PostgreSQL 可以用 `WITH RECURSIVE` 实现受限遍历：

```sql
WITH RECURSIVE paths AS (
  SELECT r.subject_id, r.predicate, r.object_id,
         ARRAY[r.subject_id, r.object_id] AS visited,
         1 AS depth,
         r.confidence AS path_score
  FROM memory_relations r
  WHERE r.owner_id = :owner_id
    AND r.scope_id = ANY(:visible_scope_ids)
    AND r.subject_id = ANY(:seed_ids)
    AND r.status = 'active'

  UNION ALL

  SELECT p.subject_id, r.predicate, r.object_id,
         p.visited || r.object_id,
         p.depth + 1,
         LEAST(p.path_score, r.confidence)
  FROM paths p
  JOIN memory_relations r ON r.subject_id = p.object_id
  WHERE p.depth < 2
    AND r.owner_id = :owner_id
    AND r.scope_id = ANY(:visible_scope_ids)
    AND r.status = 'active'
    AND NOT r.object_id = ANY(p.visited)
)
SELECT * FROM paths
ORDER BY path_score DESC, depth ASC
LIMIT 100;
```

返回上下文必须包含可解释路径：

```text
[Bug: token expires immediately]
  --CAUSED_BY--> [Cause: naive/aware datetime mismatch]
  --RESOLVED_BY--> [Decision: normalize timestamps to UTC]
Evidence: test report T-91, diff D-22, commit abc123
```

### 17.6 不采用完整 GraphRAG 的原因

完整 GraphRAG 通常包含大规模实体关系提取、社区发现、社区摘要、全局/局部搜索，适合跨大量文档的全局主题问题。RepoForge MVP 的核心是单仓库软件工程任务，主要查询是局部实体和因果关系；全量建图会增加模型费用、错误关系、索引时间和运维复杂度。

因此第一版只实现 entity linking + 1–2 hop local search，不实现：

- 自动开放式 ontology；
- 图社区发现和全局摘要；
- 任意 Text-to-Cypher；
- 跨用户/跨项目图合并；
- 从所有代码调用边复制 Memory Graph；
- 无证据关系和自动事实闭包推理。

### 17.7 何时引入 Neo4j

满足以下两项以上再做 ADR 评估：

- memory relations 超过约 100 万且 PostgreSQL 遍历成为已测瓶颈；
- 3 跳以上路径查询成为核心产品能力；
- 需要 PageRank、community detection、centrality 等图算法；
- 需要复杂可视化探索和 Cypher 分析；
- Memory Graph 成为独立产品，而不只是 Agent 检索的补充；
- 团队能够承担双数据库一致性、备份、权限和监控。

如果迁移到 Neo4j，PostgreSQL 中的 memory/evidence 仍是治理事实源，Neo4j 先作为可重建的查询投影，避免双写成为权威事实。

### 17.8 实施阶段

知识图谱记忆放在基础长期记忆之后：

1. 完成 memory candidate、vector/FTS 检索和作用域安全；
2. 加入 entity、relation、mention 和 evidence 表；
3. 只支持 6–10 种实体和 8–12 种关系；
4. 实现 exact entity linking；
5. 实现一跳检索并与 RRF 融合；
6. 加入二跳、cycle detection 和 revision validity；
7. 用固定问答集证明 Graph route 相比无图基线有收益；
8. 评测通过后才默认开启。

## 18. 官方资料

- LangGraph persistence：https://docs.langchain.com/oss/python/langgraph/persistence
- pgvector：https://github.com/pgvector/pgvector
- PostgreSQL Full Text Search ranking：https://www.postgresql.org/docs/current/textsearch-controls.html
- PostgreSQL recursive CTE：https://www.postgresql.org/docs/current/queries-with.html
- Microsoft GraphRAG local search：https://microsoft.github.io/graphrag/query/local_search/
- Neo4j GraphRAG retrievers：https://neo4j.com/docs/neo4j-graphrag-python/current/user_guide_rag.html

