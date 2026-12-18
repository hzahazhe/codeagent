"""Memory system: types, candidate extraction, retrieval, and promotion."""  # 模块文档字符串：说明记忆系统的核心功能（类型、候选提取、检索、晋升）

from __future__ import (
    annotations,  # 启用延迟类型注解评估，允许在定义前引用类自身（Python 3.7+ 特性）
)

from dataclasses import dataclass, field  # 导入数据类装饰器和字段默认工厂函数
from datetime import UTC, datetime  # 导入 UTC 时区对象和日期时间类
from enum import StrEnum  # 导入字符串枚举基类（成员同时也是 str 实例）
from uuid import UUID, uuid4  # 导入 UUID 类型和随机 UUIDv4 生成函数


class MemoryType(StrEnum):  # 定义记忆的四种认知类型枚举[cite: 2]
    EPISODIC = "episodic"  # 情景记忆：记录具体事件、历史任务或过往排障经历[cite: 2, 3]
    SEMANTIC = "semantic"  # 语义记忆：记录客观事实、架构规范或代码库知识[cite: 2, 3]
    PROCEDURAL = "procedural"  # 程序记忆：记录操作步骤、工作流或最佳实践规则[cite: 2, 3]
    PREFERENCE = "preference"  # 偏好记忆：记录用户明确表达的习惯或交互偏好[cite: 2, 3]


class MemoryStatus(StrEnum):  # 定义正式记忆的生命周期状态枚举[cite: 2]
    ACTIVE = "active"  # 活跃状态：当前有效，可被检索召回[cite: 2]
    SUPERSEDED = "superseded"  # 已被替代：被更新版本的记忆取代（版本链历史状态）[cite: 2, 3]
    INVALIDATED = "invalidated"  # 已失效：因代码变更或事实错误被作废[cite: 2]
    DELETED = "deleted"  # 已删除：软删除状态[cite: 2]


class CandidateStatus(StrEnum):  # 定义候选记忆的审核流转状态枚举[cite: 2]
    PROPOSED = "proposed"  # 已提议：模型刚提取出来，尚未开始校验[cite: 2]
    VALIDATING = "validating"  # 校验中：正在进行去重、安全扫描与规则检查[cite: 2]
    PROMOTED = "promoted"  # 已晋升：通过所有校验，正式写入 Memory 表[cite: 2]
    REJECTED = "rejected"  # 已拒绝：包含敏感信息、重复或不符合规范而被打回[cite: 2]
    NEEDS_HUMAN = "needs_human"  # 需人工审批：置信度未达自动晋升阈值或存在潜在冲突[cite: 2]


@dataclass  # 使用 dataclass 自动生成 __init__、__repr__ 等样板方法
class Memory:  # 正式记忆的领域对象（与数据库 ORM 解耦，供业务层流转使用）
    """A persisted memory record."""  # 类文档：表示一条已持久化的记忆记录[cite: 2]

    id: UUID = field(default_factory=uuid4)  # 记忆唯一主键 ID，默认生成随机 UUID[cite: 2]
    owner_id: UUID = field(default_factory=uuid4)  # 记忆所属用户的 ID（用于权限隔离）[cite: 2]
    scope_type: str = (
        "repository"  # 作用域类型，默认绑定到代码仓库级别（也可能是 user/project）[cite: 2, 3]
    )
    scope_id: UUID = field(default_factory=uuid4)  # 具体作用域实体的 ID[cite: 2]
    repository_id: UUID | None = None  # 关联的代码仓库 ID，为 None 时表示全局记忆[cite: 2]
    memory_type: MemoryType = MemoryType.SEMANTIC  # 记忆分类，默认为语义记忆[cite: 2]
    status: MemoryStatus = MemoryStatus.ACTIVE  # 记忆状态，默认为活跃[cite: 2]

    title: str = ""  # 记忆的简短摘要标题[cite: 2]
    content: str = ""  # 记忆的详细正文内容[cite: 2]
    tags: list[str] = field(
        default_factory=list
    )  # 分类标签列表，默认为空列表（避免可变默认参数陷阱）[cite: 2]
    confidence: float = 0.5  # 置信度分数（0.0 ~ 1.0），表示该记忆的可靠程度[cite: 2, 3]
    importance: float = 0.5  # 重要度分数（0.0 ~ 1.0），用于排序和近期召回加权[cite: 2, 3]

    valid_from_revision: str | None = (
        None  # 该记忆生效的起始 Git Commit/Revision 版本号[cite: 2, 3]
    )
    valid_until_revision: str | None = (
        None  # 该记忆失效的截止 Git Commit/Revision 版本号[cite: 2, 3]
    )
    expires_at: datetime | None = None  # 记忆的物理过期时间戳，为 None 表示永不过期[cite: 2]

    supersedes_id: UUID | None = None  # 指向被本条记忆替代的旧记忆 ID（构建版本演化链）[cite: 2, 3]
    content_hash: str = ""  # 内容的 SHA-256 哈希值，用于快速精确去重[cite: 2]
    created_at: datetime = field(
        default_factory=lambda: datetime.now(UTC)
    )  # 创建时间（UTC）[cite: 2]
    updated_at: datetime = field(
        default_factory=lambda: datetime.now(UTC)
    )  # 最后更新时间（UTC）[cite: 2]


@dataclass  # 候选记忆领域对象
class MemoryCandidate:  # 表示模型在执行任务时提取出来、尚未经过系统验证的候选记忆
    """A proposed memory not yet promoted."""  # 类文档：尚未晋升的提议记忆[cite: 2]

    id: UUID = field(default_factory=uuid4)  # 候选记录唯一 ID[cite: 2]
    run_id: UUID = field(default_factory=uuid4)  # 产生该候选记忆的 Agent 运行实例（Run）ID[cite: 2]
    node_execution_id: UUID | None = None  # 产生该候选记忆的具体工作流节点执行 ID[cite: 2]
    owner_id: UUID = field(default_factory=uuid4)  # 归属用户 ID[cite: 2]
    scope_type: str = "repository"  # 作用域类型，默认仓库级[cite: 2]
    scope_id: UUID = field(default_factory=uuid4)  # 作用域 ID[cite: 2]
    repository_id: UUID | None = None  # 关联的仓库 ID[cite: 2]

    proposed_type: MemoryType = MemoryType.SEMANTIC  # 模型建议的记忆类型[cite: 2]
    title: str = ""  # 候选记忆标题[cite: 2]
    content: str = ""  # 候选记忆正文[cite: 2]
    confidence: float = 0.5  # 模型或提取器给出的初始置信度[cite: 2]

    evidence_refs: list[str] = field(
        default_factory=list
    )  # 支撑该记忆的证据引用列表（如产物 ID、事件序号）[cite: 2, 3]
    status: CandidateStatus = CandidateStatus.PROPOSED  # 当前审核状态，默认为已提议[cite: 2]

    duplicate_of: UUID | None = None  # 若被判定为重复，记录命中的已有正式记忆 ID[cite: 2]
    conflicts_with: list[UUID] = field(
        default_factory=list
    )  # 若检测到语义或标题冲突，记录冲突的记忆 ID 列表[cite: 2]
    created_at: datetime = field(
        default_factory=lambda: datetime.now(UTC)
    )  # 候选创建时间（UTC）[cite: 2]


@dataclass  # 记忆检索请求参数对象
class MemoryQuery:  # 封装执行一次记忆检索所需的所有过滤条件与预算限制
    """Query for memory retrieval."""  # 类文档：记忆检索查询对象[cite: 2]

    owner_id: UUID  # 必填：发起检索的用户 ID（硬过滤条件，确保数据隔离）[cite: 2]
    repository_id: UUID | None = None  # 可选：当前所在的代码仓库 ID[cite: 2]
    repository_revision: str | None = (
        None  # 可选：当前代码仓库的版本号（用于版本有效性过滤）[cite: 2]
    )
    run_id: UUID = field(
        default_factory=uuid4
    )  # 当前执行任务的 Run ID（用于追踪使用记录）[cite: 2]
    node_key: str = ""  # 当前执行的图节点名称[cite: 2]
    agent_role: str = ""  # 当前执行任务的 Agent 角色名称[cite: 2]
    text: str = ""  # 核心检索查询文本（用于关键词匹配与向量语义检索）[cite: 2]
    allowed_types: set[MemoryType] = field(
        default_factory=lambda: set(MemoryType)
    )  # 允许检索的记忆类型集合，默认包含全部 4 种类型[cite: 2]
    top_k: int = 8  # 期望返回的最大记忆条数，默认 8 条[cite: 2]
    token_budget: int = 1200  # 分配给记忆上下文的最大 Token 预算，默认 1200 tokens[cite: 2]


@dataclass  # 单条检索结果包装对象
class RetrievedMemory:  # 包装召回的记忆及其检索元数据（得分、来源路径、是否入选上下文）
    """A memory that was retrieved for context."""  # 类文档：为构建上下文而检索到的单条记忆[cite: 2]

    memory: Memory  # 命中的正式记忆领域对象[cite: 2]
    score: float  # 经 RRF 融合计算后的综合相关性得分[cite: 2]
    retrieval_route: str = (
        ""  # 召回该记忆的主导路径标识（如 exact、lexical、vector、recent）[cite: 2]
    )
    included_in_context: bool = (
        False  # 经过 Token 预算裁剪后，最终是否真正放入了 Prompt 上下文[cite: 2]
    )
