"""
仓库（Repository）领域 ORM 模型 ─────────────────────────────────

仓库是整个系统的"知识来源"。用户导入一个本地 Git 仓库后，
系统会对代码进行索引（解析符号、生成向量），然后 Agent 才能理解代码。

核心聚合关系:
  Repository 1──* RepositoryRevision 1──* CodeChunk
                                           ├── Symbol
                                           └── SymbolEdge

学习要点（校招面试高频考点）:
- 版本化索引（Snapshot/MVCC 思想）：一个物理 Git 仓库可以有多个 Revision，
  每次重新索引产生新版本而不覆盖旧版本，防止正在执行的 Agent 读到半成品索引
- 混合检索底座（Hybrid Retrieval）：
  * Symbol + SymbolEdge：基于 Tree-sitter AST 提取的轻量级代码知识图谱（结构召回）
  * CodeChunk + pgvector：基于语义向量的稠密检索（语义召回）
  * File.content_hash：基于内容哈希判断文件变更，支撑增量索引
- SQLAlchemy 2.0 现代声明式风格：使用 Mapped[T] + mapped_column(...) 获得完整的静态类型检查
"""

# 延迟求值类型注解：允许在类定义中前向引用尚未声明的关联模型（如 Repository 中引用 RepositoryRevision）
from __future__ import annotations

# 标准库 uuid 模块，提供 UUID 类型供 SQLAlchemy Mapped[uuid.UUID] 注解使用
import uuid
# 标准库 datetime，用于映射带时区的索引完成时间字段
from datetime import datetime
# StrEnum 使状态/种类枚举兼具字符串值与强类型约束，便于 ORM 枚举列与业务层互操作
from enum import StrEnum

# pgvector 的 SQLAlchemy 列类型，用于在 PostgreSQL 中存储固定维度的浮点向量并支持余弦/L2 索引检索
from pgvector.sqlalchemy import Vector  # type: ignore[import-untyped]
# 导入 SQLAlchemy 常用列类型与约束构造器
from sqlalchemy import (
    Boolean,  # 布尔列（如标识是否为二进制文件）
    DateTime,  # 日期时间列（配合 timezone=True 映射为 PostgreSQL timestamptz）
    ForeignKey,  # 外键约束，维护表间引用完整性
    Integer,  # 整型列（行号、计数、向量维度等）
    String,  # 定长/限长可变字符串列（VARCHAR）
    Text,  # 无限长文本列（源码正文、签名、文档注释等）
    UniqueConstraint,  # 联合唯一约束，在数据库层兜底防重复写入
)
# PostgreSQL 专有 UUID 列类型（原生 16 字节存储，比存 VARCHAR(36) 更省空间且索引更快）
from sqlalchemy.dialects.postgresql import UUID
# SQLAlchemy 2.0 ORM 核心：Mapped 提供静态类型推断，mapped_column 定义列属性，relationship 定义对象图导航
from sqlalchemy.orm import Mapped, mapped_column, relationship

# 导入项目公共 ORM 基础设施：统一基类 Base、多租户预留 OwnerMixin、自动时间戳 TimestampMixin、时间有序主键生成器 new_uuid7、枚举对齐工厂 pg_enum
from repoforge_core.shared.infrastructure.orm_base import (
    Base,
    OwnerMixin,
    TimestampMixin,
    new_uuid7,
    pg_enum,
)

# ═════════════════════════════════════════════════════════════════
# 仓库聚合根
# ═════════════════════════════════════════════════════════════════


class RepositoryStatus(StrEnum):
    """仓库的索引状态机枚举：反映仓库当前是否已具备可检索的知识索引。"""

    REGISTERED = "registered"  # 已登记注册，但尚未触发或完成首次索引
    INDEXING = "indexing"  # 后台 Worker 正在解析代码与生成向量
    INDEXED = "indexed"  # 索引完成，可供 Agent 进行代码搜索与问答
    INDEX_FAILED = "index_failed"  # 索引过程发生错误，需要排查或重试


# 继承 Base（成为 ORM 表映射类）、OwnerMixin（带 owner_id）、TimestampMixin（带 created_at/updated_at）
class Repository(Base, OwnerMixin, TimestampMixin):
    """
    仓库聚合根——代表一个被系统管理的 Git 仓库。

    重要约束: 存储的是"仓库注册信息"，不是代码本身。
    代码仍在你本地磁盘，系统只记录路径并建立索引（写操作只在独立 git worktree 沙箱中执行）。
    """

    # 对应 PostgreSQL 中的物理表名
    __tablename__ = "repositories"

    # 主键：PostgreSQL 原生 UUID，as_uuid=True 表示在 Python 侧自动转换为 uuid.UUID 对象；默认使用 UUIDv7 保证 B-Tree 顺序写入性能
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    # 仓库展示名称，非空，最大长度 255
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # source_path: 本地 Git 仓库的绝对路径，系统只读取，绝不修改此路径（安全边界）
    source_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    # 默认分支名（如 main/master），创建 worktree 或索引基准时使用
    default_branch: Mapped[str] = mapped_column(String(255), default="main")
    # 当前仓库的索引状态，默认刚注册时为 REGISTERED（严格对齐 PG 类型 repository_status 与小写枚举值）
    status: Mapped[RepositoryStatus] = mapped_column(
        pg_enum(RepositoryStatus, "repository_status"), default=RepositoryStatus.REGISTERED
    )
    # active_revision_id: 当前对外生效的索引版本指针（类似原子切换指针）；未索引前可为空，且刻意不建循环外键避免双向依赖死锁
    active_revision_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # 元数据（从 Git 配置或代码扫描自动提取，允许为空）
    remote_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    # 仓库简介（可能较长，使用 Text 类型）
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 仓库主编程语言（如 "python"、"typescript"），便于前端展示和检索过滤
    language: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # 一对多关联：一个仓库拥有多个索引版本；lazy="selectin" 使用额外一条 IN 查询预加载，避免异步 SQLAlchemy 中懒加载触发 MissingGreenlet 及 N+1 问题
    revisions: Mapped[list[RepositoryRevision]] = relationship(
        back_populates="repository", lazy="selectin"
    )

    def __repr__(self) -> str:
        # 自定义调试字符串表示，日志排查时一目了然展示仓库名与状态
        return f"<Repository {self.name} ({self.status})>"


# ═════════════════════════════════════════════════════════════════
# 索引版本（Revision）
# ═════════════════════════════════════════════════════════════════


class RepositoryRevision(Base, OwnerMixin, TimestampMixin):
    """
    仓库的索引版本——代表一次完整的代码索引快照。

    为什么要版本化（高频架构设计面试题）？
    - 代码会变（新 commit），索引需要更新
    - 每次更新不能原地覆盖旧索引（正在运行的 Agent 可能依赖旧版本的一致性视图）
    - 所以采用"新索引 = 新 Revision"的不可变快照模式，索引完成后再原子切换 Repository.active_revision_id，
      旧版本保留直到不再被任何 Run 引用后再清理

    唯一约束: (repository_id, commit_sha, parser_version)
    同一份代码用同一版解析器只会索引一次，实现天然幂等与去重。
    """

    # 对应物理表名
    __tablename__ = "repository_revisions"
    # 表级联合唯一约束：从数据库层保证同一仓库+同一 commit+同一解析器版本不会产生重复快照
    __table_args__ = (
        UniqueConstraint(
            "repository_id", "commit_sha", "parser_version", name="uq_revision_commit"
        ),
    )

    # 主键：时间有序的 UUIDv7
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    # 归属仓库外键；加 index=True 加速按仓库查询所有历史版本
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("repositories.id"), nullable=False, index=True
    )
    # commit_sha: Git commit SHA（SHA-1 为 40 位，预留 64 位兼容 SHA-256），精确标识索引对应的代码版本
    commit_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    # parser_version: Tree-sitter 解析器版本号，解析规则升级后通过版本号区分以触发重新索引
    parser_version: Mapped[str] = mapped_column(String(32), nullable=False)
    # embedding_model: 生成向量使用的模型名称，不同模型的向量空间不可混用比较
    embedding_model: Mapped[str] = mapped_column(String(128), nullable=False)
    # embedding_dim: 向量维度（如 1536），用于在检索前校验查询向量与库内向量维度一致
    embedding_dim: Mapped[int] = mapped_column(Integer, nullable=False)
    # 索引统计信息：用于前端展示进度/规模以及运维监控
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    # 本次索引提取出的代码符号总数
    symbol_count: Mapped[int] = mapped_column(Integer, default=0)
    # 本次索引切分出的代码检索块总数
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    # indexed_at: 索引真正完成的时间戳（带时区 UTC），未完成或失败时为 None
    indexed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # 反向多对一关联：指向所属的 Repository 聚合根
    repository: Mapped[Repository] = relationship(back_populates="revisions")
    # 一对多关联：该版本下包含的所有 CodeChunk 检索块
    chunks: Mapped[list[CodeChunk]] = relationship(back_populates="revision")

    def __repr__(self) -> str:
        # 展示 8 位短 commit SHA 和解析器版本，符合 Git 习惯且便于调试
        return f"<Revision {self.commit_sha[:8]} (parser={self.parser_version})>"


# ═════════════════════════════════════════════════════════════════
# 代码符号
# ═════════════════════════════════════════════════════════════════


class SymbolKind(StrEnum):
    """代码符号类型枚举（对多语言 Tree-sitter AST 节点类型的统一抽象）。"""

    FUNCTION = "function"  # 顶层函数
    METHOD = "method"  # 类成员方法
    CLASS = "class"  # 类/结构体定义
    VARIABLE = "variable"  # 模块级常量或变量
    IMPORT = "import"  # 导入语句符号
    MODULE = "module"  # 文件/模块级符号


# 子实体不混入 OwnerMixin/TimestampMixin：它们严格隶属于某个不可变的 Revision，减少冗余列与存储开销
class Symbol(Base):
    """
    代码符号——函数名、类名等标识符的结构化记录。

    例如 Python 代码:
        class UserService:
            def get_user(self, user_id): ...

    会产生一个 CLASS 符号 "UserService" 和一个 METHOD 符号 "get_user"。
    用于按符号名精确跳转定义（Go to Definition）及支撑轻量级知识图谱。
    """

    # 对应物理表名
    __tablename__ = "symbols"

    # 主键：UUIDv7
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    # 所属索引版本外键；加索引以支持按 revision_id 快速过滤当前活跃版本
    revision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("repository_revisions.id"), nullable=False, index=True
    )
    # 符号所在文件相对于仓库根目录的路径
    file_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    # kind: FUNCTION | CLASS | METHOD | ...，用于按符号种类筛选检索（严格对齐 PG 类型 symbol_kind）
    kind: Mapped[SymbolKind] = mapped_column(pg_enum(SymbolKind, "symbol_kind"), nullable=False)
    # name: 短符号名，如 "get_user"，用于快速关键字匹配
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # qualified_name: 全限定名，如 "services.user.UserService.get_user"，解决不同模块同名函数冲突
    qualified_name: Mapped[str] = mapped_column(String(1024), nullable=False)
    # span: JSON 格式的行列位置范围 {"start_line": 45, "end_line": 50, ...}，用于精准切片读取源码
    span: Mapped[str] = mapped_column(Text, nullable=False)
    # signature: 函数/方法签名，如 "def get_user(self, user_id: int) -> User"，可在不读函数体时快速提供接口上下文
    signature: Mapped[str | None] = mapped_column(Text, nullable=True)
    # docstring: 提取的文档注释，辅助理解符号职责并提升语义检索效果
    docstring: Mapped[str | None] = mapped_column(Text, nullable=True)

    def __repr__(self) -> str:
        # 输出形如 <Symbol method:get_user> 的可读描述
        return f"<Symbol {self.kind}:{self.name}>"


# ═════════════════════════════════════════════════════════════════
# 符号关系边
# ═════════════════════════════════════════════════════════════════


class EdgeType(StrEnum):
    """符号之间的有向关系类型枚举。"""

    DEFINES = "defines"  # 定义关系（如类定义方法、模块定义函数）
    REFERENCES = "references"  # 引用关系（读取变量或类型标注引用）
    CALLS = "calls"  # 调用关系（函数 A 调用函数 B）
    INHERITS = "inherits"  # 继承/实现关系（子类继承父类）
    IMPORTS = "imports"  # 模块导入依赖关系


class SymbolEdge(Base):
    """
    符号关系边——描述代码符号之间的引用与依赖关系（有向图边表）。

    例如: get_user 函数中调用了 database.query → 生成一条 CALLS 边。

    设计取舍（面试亮点）：
    这是轻量级的"代码知识图谱"，不追求完整静态类型推断或跨语言编译器级分析，
    而是以极低成本支撑代码检索时的"结构召回（structural recall）"——
    即当语义搜索命中一个函数时，顺着边把它的调用者和被调用者一并召回给 LLM。
    """

    # 对应物理表名
    __tablename__ = "symbol_edges"
    # 联合唯一约束：同一版本下，同一源符号对同一目标的同类关系只存一条边（去重）
    __table_args__ = (
        UniqueConstraint("revision_id", "source_symbol_id", "target_key", "edge_type"),
    )

    # 主键：UUIDv7
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    # 所属索引版本外键；加索引支持按版本隔离图谱查询
    revision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("repository_revisions.id"), nullable=False, index=True
    )
    # source_symbol_id: 源符号外键（调用方/引用方），加索引加速出边遍历
    source_symbol_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("symbols.id"), nullable=False, index=True
    )
    # target_key: 目标符号的全限定名（之所以用字符串而非外键，是因为目标可能是第三方外部依赖，不在本仓库 symbols 表中）
    target_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    # 边的关系类型（CALLS / IMPORTS / INHERITS 等，严格对齐 PG 类型 edge_type）
    edge_type: Mapped[EdgeType] = mapped_column(pg_enum(EdgeType, "edge_type"), nullable=False)

    def __repr__(self) -> str:
        # 输出关系边类型便于调试
        return f"<Edge {self.edge_type}>"


# ═════════════════════════════════════════════════════════════════
# 代码检索块
# ═════════════════════════════════════════════════════════════════


class CodeChunk(Base):
    """
    代码检索块——代码 RAG 的最小检索与组装单元。

    相比按固定字符数硬切（Naive Chunking），代码检索通常结合 AST 语法边界切分：
    一个大函数可能被拆成多个 chunk，每个 chunk 包含:
    - 源代码文本（text）
    - 向量嵌入（embedding，用于语义搜索）
    - 关联的符号信息（symbol_id，桥接向量召回与符号图谱）
    - Token 数量（token_count，用于严格控制塞给 LLM 的上下文窗口预算）

    每个 chunk 的 embedding 由 PostgreSQL pgvector 列存储，
    查询时做余弦相似度（Cosine Similarity）排序。
    """

    # 对应物理表名
    __tablename__ = "code_chunks"

    # 主键：UUIDv7
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    # 所属索引版本外键；加索引以保证检索时先按 revision_id 隔离范围
    revision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("repository_revisions.id"), nullable=False, index=True
    )
    # 所属文件路径，用于展示引用来源及按目录过滤
    file_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    # 关联的代码符号 ID（可为空，例如文件头注释、散落配置等不属于特定函数/类的代码片段）
    symbol_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("symbols.id"), nullable=True
    )
    # chunk_type: 块类型标签，如 "function_body" | "class_definition" | "file_header"，便于检索排序加权
    chunk_type: Mapped[str] = mapped_column(String(64), nullable=False)
    # text: chunk 对应的原始源代码文本
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # token_count: 该 chunk 预估算的 token 数，在组装 Prompt 时按预算截断，避免超出 LLM 上下文上限
    token_count: Mapped[int] = mapped_column(Integer, default=0)
    # embedding: 语义向量列，使用 pgvector 的 Vector(1536) 存储（nullable=True 允许先落库文本再异步补写向量）
    # 注意: pgvector 的 vector(n) 维度在建表时必须固定，若更换不同维度模型需通过数据库迁移调整列定义
    embedding: Mapped[list[float] | None] = mapped_column(Vector(1536), nullable=True)
    # 源码起始行号（1-based），用于精确引用定位（如 file.py:10-45）
    start_line: Mapped[int] = mapped_column(Integer, nullable=False)
    # 源码结束行号
    end_line: Mapped[int] = mapped_column(Integer, nullable=False)

    # 多对一关联：回到所属的索引版本对象
    revision: Mapped[RepositoryRevision] = relationship(back_populates="chunks")

    def __repr__(self) -> str:
        # 展示块类型及代码位置，方便定位 RAG 召回结果
        return f"<CodeChunk {self.chunk_type} @ {self.file_path}:{self.start_line}>"


# ═════════════════════════════════════════════════════════════════
# 文件表
# ═════════════════════════════════════════════════════════════════


class File(Base):
    """
    文件记录——仓库中每个被扫描/索引的文件清单。

    核心用途：记录文件的语言、内容哈希和大小，在下次触发新 Revision 索引时，
    对比 content_hash 即可识别哪些文件未变化，从而直接复用旧解析结果实现增量索引。
    """

    # 对应物理表名
    __tablename__ = "files"
    # 联合唯一约束：同一索引版本下，每个文件路径唯一
    __table_args__ = (UniqueConstraint("revision_id", "path"),)

    # 主键：UUIDv7
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    # 所属索引版本外键；加索引加速按版本列举文件树
    revision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("repository_revisions.id"), nullable=False, index=True
    )
    # 相对于仓库根目录的文件路径
    path: Mapped[str] = mapped_column(String(1024), nullable=False)
    # 识别出的编程语言（如 "python"、"go"），非代码文件或未知类型可为空
    language: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # content_hash: 文件内容的 SHA-256 十六进制摘要（定长 64 字符），用于快速判断文件内容是否发生变化
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # 文件字节大小，可用于跳过超大生成文件（如打包产物）
    size: Mapped[int] = mapped_column(Integer, default=0)
    # 是否为二进制文件（如图片、可执行文件）；二进制文件不做 AST 解析与向量化
    is_binary: Mapped[bool] = mapped_column(Boolean, default=False)
