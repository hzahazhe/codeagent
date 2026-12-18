"""
统一 ORM 元数据导出 ──────────────────────────────────────────

此模块集中导入项目中的所有 ORM 模型，确保 SQLAlchemy 的 Base.metadata
中完整注册了全部表定义，这样 Alembic 的 `autogenerate` 才能自动检测模型变更并生成数据库迁移脚本。

工作原理（Python 模块导入副作用 + SQLAlchemy 元类注册机制）:
1. 每个业务模块定义自己的 ORM 模型类，继承自公共基类 Base
2. 在 Python 中，只有当模块被实际 import 执行时，class 语句才会运行，进而触发 DeclarativeBase 元类把表注册到 `Base.metadata.tables`
3. Alembic 的 `env.py` 只需导入本模块的 `metadata`，即可一次性加载全量表结构，并与数据库当前 Schema 做 diff
4. 这里所有模型导入都附带 `# noqa: F401`，是明确告知 Ruff/Flake8："这些符号虽未在当前文件被调用，但导入本身为了触发注册副作用，不可删除"

如果你新增了一个 ORM 模型，记得在这里添加 import，否则 Alembic 会"看不见"这张新表！
"""

# 延迟求值类型注解
from __future__ import annotations

# ── 1. 评测（Evaluation）模块 ORM 模型：导入以注册评测集、用例、评测运行与结果表 ──
# 评测模型
from repoforge_core.evaluations.orm_models import (  # noqa: F401
    EvaluationCase,  # 单个评测测试用例表
    EvaluationResult,  # 单条用例的评测打分与结果表
    EvaluationRun,  # 一次完整评测执行记录表
    EvaluationSuite,  # 评测套件聚合表
)

# ── 2. 记忆（Memory）模块 ORM 模型：导入以注册长期记忆、候选记忆与使用追踪表 ──
# 记忆模型
from repoforge_core.memory.orm_models import (  # noqa: F401
    Memory,  # 已生效的持久化记忆表
    MemoryCandidate,  # 待审核/待提炼的候选记忆表
    MemoryUsage,  # 记忆被检索召回和命中的使用记录表
)

# ── 3. 仓库（Repository）模块 ORM 模型：导入以注册仓库、索引版本、符号图谱、代码块与文件表 ──
# 仓库模型
from repoforge_core.repositories.domain.models import (  # noqa: F401
    CodeChunk,  # 代码向量检索块表（含 pgvector 向量列）
    File,  # 仓库文件清单与哈希表
    Repository,  # 仓库聚合根表
    RepositoryRevision,  # 仓库版本化索引快照表
    Symbol,  # AST 提取的代码符号表
    SymbolEdge,  # 符号间调用/继承/导入关系边表
)

# ── 4. 运行（Runs）模块 ORM 模型：导入以注册任务执行、审批、事件日志与发件箱等核心运行表 ──
# 运行模型
from repoforge_core.runs.orm_models import (  # noqa: F401
    Approval,  # 人机审批持久化表
    Artifact,  # 任务产成品表（补丁、日志、报告等）
    BackgroundTask,  # 后台异步任务状态表
    NodeExecution,  # Agent 工作流各节点执行轨迹表
    OutboxMessage,  # 事务性发件箱表（保障 DB 与 Celery 投递一致性）
    Run,  # 单次 Agent 运行主表（含租约与乐观锁版本号）
    RunEvent,  # Append-Only 运行事件流表（支撑 SSE 回放与审计）
    Task,  # 用户提交的高层任务表
    ToolCall,  # 工具调用审计与幂等记录表
)

# ── 5. 基础设施声明式基类：以上所有模型最终都已注册到此 Base.metadata 中 ──
# 基础设施模型（已由 orm_base 自身注册）
from repoforge_core.shared.infrastructure.orm_base import Base

# 导出聚合后的完整 SQLAlchemy MetaData 实例，供 Alembic env.py 的 target_metadata 直接引用
# 导出 metadata 供 Alembic 使用
metadata = Base.metadata

# 显式声明模块公开 API：外部调用方只需关心 Base 和 metadata，避免把中间注册导入的模型误当作公共导出
__all__ = [
    "Base",
    "metadata",
]
