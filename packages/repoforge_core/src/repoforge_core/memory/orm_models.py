"""
记忆系统 ORM 模型 ─────────────────────────────────────────────

Agent 需要"记忆"才能跨任务积累经验。记忆分为四种类型:

1. Episodic（情景记忆）: "上次这个 Bug 是怎么修的？"
2. Semantic（语义记忆）: "这个项目使用 UTC 存储时间"
3. Procedural（程序记忆）: "修改 API 后要先重新生成前端类型"
4. Preference（偏好记忆）: "用户说'修改前先给计划'"

记忆写入流程:
  Run 证据 → MemoryCandidate（候选） → 校验/去重 → Memories（正式记忆）

重要规则:
- 模型不能直接写正式记忆，只能提出候选
- 每个记忆必须有来源证据
- 代码事实绑定 repository revision（代码变了记忆可能过期）
- 用户偏好必须来自用户明确表达，不能从行为推断
"""

from __future__ import annotations  # 启用延迟类型注解评估

import uuid  # 导入标准库 uuid 模块，用于类型标注 uuid.UUID
from datetime import UTC, datetime  # 导入 UTC 时区和日期时间类型
from enum import StrEnum  # 导入字符串枚举基类

from pgvector.sqlalchemy import Vector  # type: ignore[import-untyped]  # 导入 pgvector 扩展的向量列类型，用于存储和检索高维 Embedding
from sqlalchemy import (  # 导入 SQLAlchemy 核心列类型与 SQL 函数构造器
    DateTime,  # 日期时间字段类型
    Float,  # 浮点数字段类型
    ForeignKey,  # 外键约束
    Integer,  # 整数字段类型
    String,  # 变长字符串字段类型 (VARCHAR)
    Text,  # 长文本字段类型 (TEXT)
    func,  # SQL 服务端函数调用器（如 func.now()）
)
from sqlalchemy.dialects.postgresql import (  # 导入 PostgreSQL 特有的二进制 JSON 和原生 UUID 列类型
    JSONB,
    UUID,
)
from sqlalchemy.orm import (  # 导入 SQLAlchemy 2.0 声明式映射类型注解与列定义函数
    Mapped,
    mapped_column,
)

from repoforge_core.shared.infrastructure.orm_base import (  # 导入项目共享的 ORM 基类、混入类与 PG 枚举工厂
    Base,  # SQLAlchemy 声明式基类
    OwnerMixin,  # 所有者混入类（自动为表添加 owner_id 字段及索引）
    new_uuid7,  # 生成时间有序的 UUIDv7 主键函数（对数据库 B-Tree 索引更友好）
    pg_enum,  # 对齐 Alembic 迁移的 PostgreSQL 原生小写枚举工厂
)

# ═════════════════════════════════════════════════════════════════
# 枚举类型
# ═════════════════════════════════════════════════════════════════


class MemoryType(StrEnum):  # ORM 层定义的记忆类型枚举（与领域层保持一致）[cite: 3]
    EPISODIC = "episodic"  # 情景记忆[cite: 3]
    SEMANTIC = "semantic"  # 语义记忆[cite: 3]
    PROCEDURAL = "procedural"  # 程序记忆[cite: 3]
    PREFERENCE = "preference"  # 偏好记忆[cite: 3]


class MemoryStatus(StrEnum):  # ORM 层定义的记忆状态枚举[cite: 3]
    ACTIVE = "active"  # 活跃可用[cite: 3]
    SUPERSEDED = "superseded"  # 已被新版本替代[cite: 3]
    INVALIDATED = "invalidated"  # 已失效[cite: 3]
    DELETED = "deleted"  # 已软删除[cite: 3]


class CandidateStatus(StrEnum):  # ORM 层定义的候选状态枚举[cite: 3]
    PROPOSED = "proposed"  # 已提议[cite: 3]
    VALIDATING = "validating"  # 校验中[cite: 3]
    PROMOTED = "promoted"  # 已晋升[cite: 3]
    REJECTED = "rejected"  # 已拒绝[cite: 3]
    NEEDS_HUMAN = "needs_human"  # 需人工确认[cite: 3]


# ═════════════════════════════════════════════════════════════════
# 正式记忆
# ═════════════════════════════════════════════════════════════════


class Memory(Base, OwnerMixin):  # 正式记忆表 ORM 模型，继承 Base 和 OwnerMixin（自带 owner_id）[cite: 3]
    """
    正式记忆——经过验证和晋升的系统知识。

    每一条记忆都有 scope（作用域），控制谁能看到:
    - user: 用户级别
    - project: 项目级别
    - repository: 仓库级别

    记忆不直接在更新行，而是采用版本链:
    old(active) → new(active, supersedes_id=old.id) → old(superseded)
    """

    __tablename__ = "memories"  # 指定 PostgreSQL 中的表名为 memories[cite: 3]

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)  # 主键 ID，默认使用按时间排序的 UUIDv7[cite: 3]
    # scope: 作用域
    scope_type: Mapped[str] = mapped_column(String(32), nullable=False)  # 作用域层级（user / project / repository），非空[cite: 3]
    scope_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)  # 作用域目标 ID，非空[cite: 3]
    repository_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)  # 关联的仓库 ID，全局记忆可为空[cite: 3]
    # memory_type: 记忆类型（严格对齐 PG 枚举 memory_type 与小写值）
    memory_type: Mapped[MemoryType] = mapped_column(pg_enum(MemoryType, "memory_type"), nullable=False)
    # status: 状态（严格对齐 PG 枚举 memory_status 与小写值）
    status: Mapped[MemoryStatus] = mapped_column(
        pg_enum(MemoryStatus, "memory_status"), default=MemoryStatus.ACTIVE
    )
    # title: 简短标题（人类可读）
    title: Mapped[str] = mapped_column(String(500), nullable=False)  # 记忆标题，最大 500 字符，非空[cite: 3]
    # content: 记忆内容
    content: Mapped[str] = mapped_column(Text, nullable=False)  # 记忆正文，无限长文本，非空[cite: 3]
    # normalized_key: 标准化键值（用于精确去重）
    normalized_key: Mapped[str | None] = mapped_column(String(512), nullable=True)  # 去空格与标点后的小写标准化键，用于近似去重与精确路由[cite: 3]
    # tags: 标签数组
    tags: Mapped[list[str]] = mapped_column(JSONB, default=list)  # 使用 JSONB 存储标签字符串列表，默认空列表[cite: 3]
    # embedding: 向量嵌入（语义检索）
    embedding: Mapped[list[float] | None] = mapped_column(Vector(1536), nullable=True)  # 1536 维 pgvector 向量列（适配 OpenAI text-embedding-3-small 等模型），可为空[cite: 3]
    embedding_model: Mapped[str | None] = mapped_column(String(128), nullable=True)  # 生成该向量的模型名称（防止混用不同模型向量）[cite: 3]
    # confidence: 置信度 (0-1)
    confidence: Mapped[float] = mapped_column(Float, default=0.5)  # 置信度浮点列，默认 0.5[cite: 3]
    # importance: 重要度 (0-1)
    importance: Mapped[float] = mapped_column(Float, default=0.5)  # 重要度浮点列，默认 0.5[cite: 3]
    # 证据和反馈计数
    evidence_count: Mapped[int] = mapped_column(Integer, default=0)  # 关联的证据数量统计[cite: 3]
    positive_feedback: Mapped[int] = mapped_column(Integer, default=0)  # 正向反馈（有用）累计次数[cite: 3]
    negative_feedback: Mapped[int] = mapped_column(Integer, default=0)  # 负向反馈（无用/错误）累计次数[cite: 3]
    # revision 范围（代码事实的记忆绑定 revision）
    valid_from_revision: Mapped[str | None] = mapped_column(String(64), nullable=True)  # 适用的起始 Git Commit Hash[cite: 3]
    valid_until_revision: Mapped[str | None] = mapped_column(String(64), nullable=True)  # 适用的结束 Git Commit Hash[cite: 3]
    # 生命周期
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # 带时区的过期时间，NULL 表示永不过期[cite: 3]
    last_verified_at: Mapped[datetime | None] = mapped_column(  # 最近一次被事实验证的时间
        DateTime(timezone=True), nullable=True  # 带时区时间戳，可为空[cite: 3]
    )
    last_accessed_at: Mapped[datetime | None] = mapped_column(  # 最近一次被检索命中的时间（用于 recent 路由排序）
        DateTime(timezone=True), nullable=True  # 带时区时间戳，可为空[cite: 3]
    )
    access_count: Mapped[int] = mapped_column(Integer, default=0)  # 被检索命中的累计次数[cite: 3]
    # 版本链
    supersedes_id: Mapped[uuid.UUID | None] = mapped_column(  # 自引用外键，指向被本条记忆替代的旧记忆主键
        UUID(as_uuid=True), ForeignKey("memories.id"), nullable=True  # 关联 memories.id，可为空[cite: 3]
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)  # 64 位十六进制 SHA-256 哈希串，非空[cite: 3]
    schema_version: Mapped[int] = mapped_column(Integer, default=1)  # 记忆数据结构版本号，便于未来数据迁移[cite: 3]
    # 创建信息
    created_by: Mapped[str] = mapped_column(String(32), nullable=False, default="system")  # 创建者标识（如 memory-promoter），默认 system[cite: 3]
    created_at: Mapped[datetime] = mapped_column(  # 记录创建时间
        DateTime(timezone=True),  # 带时区时间戳
        default=lambda: datetime.now(UTC),  # Python 侧默认生成当前 UTC 时间
        server_default=func.now(),  # 数据库服务端默认使用 NOW()
    )
    updated_at: Mapped[datetime] = mapped_column(  # 记录最后更新时间
        DateTime(timezone=True),  # 带时区时间戳
        default=lambda: datetime.now(UTC),  # Python 侧默认时间
        server_default=func.now(),  # 数据库服务端默认时间
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # 软删除时间戳，非空表示已删除[cite: 3]

    def __repr__(self) -> str:  # 定义对象的调试字符串表示形式
        return f"<Memory [{self.memory_type}] {self.title[:30]}>"  # 输出记忆类型和前 30 个字符的标题[cite: 3]


# ═════════════════════════════════════════════════════════════════
# 记忆候选
# ═════════════════════════════════════════════════════════════════


class MemoryCandidate(Base, OwnerMixin):  # 记忆候选表 ORM 模型，隔离模型输出与正式知识库[cite: 3]
    """
    记忆候选——模型提出的、尚未验证的知识。

    只有经过证据验证、去重检查和晋升策略测试的候选
    才能成为正式记忆（Memory 表）。
    """

    __tablename__ = "memory_candidates"  # 指定数据库表名为 memory_candidates[cite: 3]

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)  # 主键 ID（UUIDv7）[cite: 3]
    # 来源
    run_id: Mapped[uuid.UUID] = mapped_column(  # 外键关联到产生该候选的 runs 表主键
        UUID(as_uuid=True), ForeignKey("runs.id"), nullable=False  # 非空外键约束[cite: 3]
    )
    node_execution_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)  # 产生候选的工作流节点执行 ID，可为空[cite: 3]
    # scope
    scope_type: Mapped[str] = mapped_column(String(32), nullable=False)  # 目标作用域类型，非空[cite: 3]
    scope_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)  # 目标作用域 ID，非空[cite: 3]
    repository_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)  # 关联仓库 ID，可为空[cite: 3]
    # 候选内容（复用 PG 枚举类型 memory_type，故 create_type=False 与 0001_initial.py 一致）
    proposed_type: Mapped[MemoryType] = mapped_column(
        pg_enum(MemoryType, "memory_type", create_type=False), nullable=False
    )
    title: Mapped[str] = mapped_column(String(500), nullable=False)  # 候选标题，最大 500 字符[cite: 3]
    content: Mapped[str] = mapped_column(Text, nullable=False)  # 候选正文，长文本[cite: 3]
    normalized_key: Mapped[str | None] = mapped_column(String(512), nullable=True)  # 标准化去重键，可为空[cite: 3]
    confidence: Mapped[float] = mapped_column(Float, default=0.5)  # 提议置信度，默认 0.5[cite: 3]
    # extraction_reason: 为什么模型认为该提取这条记忆
    extraction_reason: Mapped[str | None] = mapped_column(Text, nullable=True)  # 提取理由（若非空且为偏好类记忆，则视为模型推断而非用户明示，不会自动晋升）[cite: 1, 3]
    # evidence_refs: 证据引用 ["artifact:uuid", "event:seq", ...]
    evidence_refs: Mapped[list[str]] = mapped_column(JSONB, default=list)  # JSONB 数组，存储支撑该记忆的原始产物或事件引用[cite: 3]
    # 状态（严格对齐 PG 枚举 candidate_status 与小写值）
    status: Mapped[CandidateStatus] = mapped_column(
        pg_enum(CandidateStatus, "candidate_status"), default=CandidateStatus.PROPOSED
    )
    # 去重和冲突
    duplicate_of: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)  # 若重复，记录已存在的 Memory ID[cite: 3]
    conflicts_with: Mapped[list[str]] = mapped_column(JSONB, default=list)  # JSONB 数组，记录存在冲突的记忆 ID 列表[cite: 3]
    # 审查
    review_notes: Mapped[str | None] = mapped_column(Text, nullable=True)  # 系统校验失败或人工审批的备注说明[cite: 3]
    created_at: Mapped[datetime] = mapped_column(  # 候选创建时间
        DateTime(timezone=True),  # 带时区时间戳
        default=lambda: datetime.now(UTC),  # Python 侧默认 UTC 时间
        server_default=func.now(),  # 数据库服务端默认 NOW()
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # 最终裁决（晋升或拒绝）的时间戳[cite: 3]

    def __repr__(self) -> str:  # 定义候选对象的调试字符串表示
        return f"<MemoryCandidate [{self.status}] {self.title[:30]}>"  # 输出状态和前 30 字符标题[cite: 3]


# ═════════════════════════════════════════════════════════════════
# 记忆使用记录
# ═════════════════════════════════════════════════════════════════


class MemoryUsage(Base):  # 记忆使用遥测表 ORM 模型，用于闭环评估检索质量（不继承 OwnerMixin）[cite: 3]
    """
    记忆使用记录——追踪哪些记忆被检索、使用和反馈。

    这用于评估记忆系统的效果:
    - 检索到了但不放入上下文 = 检索噪声
    - 放入了但不引用 = 记忆价值低
    - 引用了但用户没用 = 需要调整权重
    """

    __tablename__ = "memory_usage"  # 指定数据库表名为 memory_usage[cite: 3]

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)  # 主键 ID（UUIDv7）[cite: 3]
    memory_id: Mapped[uuid.UUID] = mapped_column(  # 外键关联到被检索的 memories 表主键
        UUID(as_uuid=True), ForeignKey("memories.id"), nullable=False, index=True  # 非空且建立 B-Tree 索引以加速按记忆统计[cite: 3]
    )
    run_id: Mapped[uuid.UUID] = mapped_column(  # 外键关联到发生检索的 runs 表主键
        UUID(as_uuid=True), ForeignKey("runs.id"), nullable=False  # 非空外键约束[cite: 3]
    )
    node_execution_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)  # 具体工作流节点执行 ID，可为空[cite: 3]
    # retrieval_rank: 检索排名（1-based）
    retrieval_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 检索排序名次（从 1 开始），可为空[cite: 3]
    # retrieval_score: 检索分数
    retrieval_score: Mapped[float | None] = mapped_column(Float, nullable=True)  # 检索融合得分，可为空[cite: 3]
    # included_in_context: 是否被放入 Agent 上下文
    included_in_context: Mapped[bool] = mapped_column(default=False)  # 布尔标记：是否通过 Token 预算筛选并注入 Prompt[cite: 3]
    # cited_in_output: Agent 是否在输出中引用
    cited_in_output: Mapped[bool] = mapped_column(default=False)  # 布尔标记：Agent 最终回复中是否实际引用了该记忆[cite: 3]
    # usefulness_feedback: 用户有用性反馈 (-1/0/1)
    usefulness_feedback: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 用户显式反馈评分（-1 负面，0 中立，1 正面）[cite: 3]
    created_at: Mapped[datetime] = mapped_column(  # 记录创建时间
        DateTime(timezone=True),  # 带时区时间戳
        default=lambda: datetime.now(UTC),  # Python 侧默认 UTC 时间
        server_default=func.now(),  # 数据库服务端默认 NOW()
    )

    def __repr__(self) -> str:  # 定义使用记录的调试字符串表示
        return f"<MemoryUsage mem={self.memory_id} run={self.run_id}>"  # 输出关联的记忆 ID 和运行 ID[cite: 3]
