"""
评测系统 ORM 模型 ────────────────────────────────────────────

评测是 RepoForge 的"质量门禁"。用人造测试用例系统化衡量
Agent 在不同场景下的表现，防止修改后性能退化。

核心结构:
  EvaluationSuite 1──* EvaluationCase 1──* EvaluationResult
                                           └──* EvaluationRun (一次批量执行)

- Suite: 一组测试用例（如 "Python Bug Fix 基础集"）
- Case: 单个测试用例（输入、期望输出、验收标准）
- Run: 一次评测批量执行
- Result: 单个用例的执行结果

【校招面试备考要点】
1. 数据建模分层：将静态资产（Suite/Case）与动态执行记录（Run/Result）解耦，
   便于同一套用例在不同 Graph/Prompt 版本间反复回放，形成可追踪的纵向回归基线。
2. SQLAlchemy 2.0 声明式写法：使用 `Mapped[T]` + `mapped_column(...)` 获得完整静态类型推导。
3. PostgreSQL 特有类型：`UUID(as_uuid=True)` 兼顾存储紧凑与 Python 原生 `uuid.UUID` 互操作；
   `JSONB` 支持二进制存储与 GIN 索引，适配半结构化的评测指标与验收标准。
4. 主键选型：使用时间有序的 UUIDv7（`new_uuid7`）替代随机 UUIDv4，避免 B+ 树频繁页分裂。
"""

# 启用 PEP 563 延迟求值类型注解：注解以字符串形式延迟解析，支持前向引用并降低导入期开销
from __future__ import annotations

# 标准库 UUID 类型，用于强类型标注主键与外键字段
import uuid

# UTC 时区常量与 datetime 类型，统一使用带时区的 UTC 时间避免跨环境时区歧义
from datetime import UTC, datetime

# Python 3.11+ 的 StrEnum：枚举成员同时是 str 子类，序列化与日志输出无需手动 `.value`
from enum import StrEnum

# Any 用于标注 JSONB 字段中结构灵活的动态字典值
from typing import Any

# 导入 SQLAlchemy 核心列类型与 SQL 函数构造器
from sqlalchemy import (
    DateTime,  # 日期时间列类型，配合 timezone=True 生成 PostgreSQL 的 TIMESTAMPTZ
    ForeignKey,  # 外键约束，维护表间引用完整性
    Integer,  # 整型列，用于计数与排序序号
    String,  # 变长字符串列（VARCHAR），用于有明确长度上限的短文本
    Text,  # 无固定长度上限的文本列，用于任务描述、错误信息等长文本
    func,  # SQL 函数工厂，此处用于生成数据库侧默认时间表达式 `func.now()`
)

# 导入 PostgreSQL 方言专有列类型：JSONB（二进制 JSON）与原生 UUID 类型
from sqlalchemy.dialects.postgresql import JSONB, UUID

# SQLAlchemy 2.0 类型化 ORM 核心 API：Mapped 声明属性类型，mapped_column 声明列元信息
from sqlalchemy.orm import Mapped, mapped_column

# 导入项目公共 ORM 基类、混入类与 PG 枚举工厂，统一表结构约定（主键生成、归属人、审计时间戳、枚举对齐）
from repoforge_core.shared.infrastructure.orm_base import (
    Base,  # SQLAlchemy DeclarativeBase 基类，所有 ORM 模型共享同一 MetaData
    OwnerMixin,  # 多租户/归属人混入类（提供 owner/tenant 相关归属字段）
    TimestampMixin,  # 审计时间戳混入类（提供 created_at/updated_at 字段）
    new_uuid7,  # UUIDv7 生成函数：高位包含毫秒级时间戳，写入 PostgreSQL B+ 树索引更友好
    pg_enum,  # 对齐 Alembic 迁移的 PostgreSQL 原生小写枚举工厂
)


# 评测套件表：继承 Base 获得 ORM 映射能力，继承 OwnerMixin/TimestampMixin 获得归属与审计字段
class EvaluationSuite(Base, OwnerMixin, TimestampMixin):
    """
    评测套件——一组相关的测试用例。

    例如:
    - "Python Bug Fix 基础集": 5 个常见 Python Bug
    - "代码问答精度集": 20 个问答对
    - "安全工作区隔离集": 路径逃逸、危险命令等
    """

    # 显式指定数据库表名，使用复数蛇形命名符合 SQL 惯例
    __tablename__ = "evaluation_suites"

    # 主键 ID：PostgreSQL 原生 UUID 存储，as_uuid=True 让 Python 侧直接读写 uuid.UUID 对象，默认生成 UUIDv7
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    # 套件名称：最长 255 字符，非空，供界面展示与按名称检索
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # 套件详细说明：使用 Text 避免长度截断，允许为空（Mapped[str | None] 与 nullable=True 保持一致）
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # metrics: 该 suite 关注的核心指标列表 ["pass_rate", "token_efficiency", ...]
    # 使用 JSONB 存储字符串列表；注意 default 传入可调用对象 list 而非字面量 []，避免共享可变默认值
    metrics: Mapped[list[str]] = mapped_column(JSONB, default=list)
    # case_count: 用例数量（冗余，便于列表展示）
    # 典型空间换时间反范式设计：套件列表页无需每次都做 COUNT(*) 聚合子查询，写入用例时同步维护即可
    case_count: Mapped[int] = mapped_column(Integer, default=0)

    # 调试友好字符串表示：日志与 REPL 中能一眼看到套件名与用例总数
    def __repr__(self) -> str:
        # 返回包含关键辨识信息的对象摘要字符串
        return f"<EvalSuite {self.name} ({self.case_count} cases)>"


# 评测用例表：属于某个 EvaluationSuite，保存单条可重复回放的测试输入与黄金标准
class EvaluationCase(Base):
    """
    评测用例——单个可重复执行的测试场景。

    包含:
    - 输入（用户会提交的任务描述）
    - 期望输出标准（Gold）
    - 验收条件（什么算通过）
    """

    # 映射数据库表名 evaluation_cases
    __tablename__ = "evaluation_cases"

    # 主键 ID：同样使用 UUIDv7 保证分布式唯一性与插入局部性
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    # 外键关联到 evaluation_suites.id：非空且建独立索引（index=True），加速“按套件查所有用例”的高频查询
    suite_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("evaluation_suites.id"), nullable=False, index=True
    )
    # name: 用例名称，如 "Fix negative amount bug"
    # 用例人类可读标识，非空，便于报告和排查定位
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # task_type: 任务类型
    # 如 "code_question" / "bug_fix" / "small_feature" / "security"，用 String(64) 留出扩展新类型的余地
    task_type: Mapped[str] = mapped_column(String(64), nullable=False)
    # task_request: 模拟用户输入的任务描述
    # 可能包含较长上下文或复现步骤，因此采用 Text 类型
    task_request: Mapped[str] = mapped_column(Text, nullable=False)
    # golden_standard: 期望输出标准（用于自动评分）
    # {"required_files_changed": ["order.py"], "must_contain": ["if amount < 0"], ...}
    # 不同任务类型验收字段差异大，用 JSONB 灵活表达而无需频繁改表（schema migration）
    golden_standard: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    # constraints: 约束条件
    # 存放该用例附加限制（如超时时间、最大修复轮数、禁止触碰的文件等），默认空字典
    constraints: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    # expected_verdict: "pass" | "fail"（期望 Agent 输出）
    # 支持反向测试用例（例如期望系统拒绝或判定 fail 的场景），可为空表示沿用默认策略
    expected_verdict: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # order: 排序
    # 显式保存用例在套件中的展示/执行顺序，避免仅依赖主键或插入顺序带来的不确定性
    order: Mapped[int] = mapped_column(Integer, default=0)

    # 调试友好字符串表示：直观打印用例名称
    def __repr__(self) -> str:
        # 返回用例名称摘要
        return f"<EvalCase {self.name}>"


# 评测批量执行的状态枚举：继承 StrEnum 既保证有限状态机约束，又可直接当字符串使用
class EvaluationRunStatus(StrEnum):
    # 已创建但尚未开始执行（排队态）
    PENDING = "pending"
    # 正在逐条执行套件中的用例（运行态）
    RUNNING = "running"
    # 全部用例执行完毕并已落库汇总（正常终态）
    COMPLETED = "completed"
    # 批量评测流程发生未捕获异常而中断（异常终态）
    FAILED = "failed"


# 评测批量执行记录表：记录“某次在特定 Graph/Prompt 版本上运行某套件”的完整快照
class EvaluationRun(Base):
    """一次评测批量执行"""

    # 映射数据库表名 evaluation_runs
    __tablename__ = "evaluation_runs"

    # 主键 ID：每次批量执行的唯一标识，UUIDv7 使其天然按创建时间近似递增
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    # 外键指向所属套件，并建立索引，便于查询某套件的历史回归趋势
    suite_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("evaluation_suites.id"), nullable=False, index=True
    )
    # graph_version: 被评测的 Graph 版本
    # 记录编排图版本（如 "software_change_v1"），使不同架构改动之间的评测结果可横向对比
    graph_version: Mapped[str] = mapped_column(String(64), nullable=False)
    # prompt_version: 被评测的 Prompt 版本
    # 记录提示词版本（如 "v1"），支持 Prompt 迭代的 A/B 回归追踪
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    # 批量执行状态：严格对齐 PG 枚举 eval_run_status 与小写值，默认初始状态为 PENDING
    status: Mapped[EvaluationRunStatus] = mapped_column(
        pg_enum(EvaluationRunStatus, "eval_run_status"), default=EvaluationRunStatus.PENDING
    )
    # summary: JSON 汇总结果
    # {"total": 20, "passed": 18, "failed": 2, "pass_rate": 0.9, ...}
    # 将聚合指标固化在 Run 级别，仪表盘读取历史记录时无需实时扫描明细表
    summary: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    # 实际开始执行的时间（TIMESTAMPTZ）；处于 PENDING 时为 None
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 实际完成执行的时间（TIMESTAMPTZ）；未完成时为 None，与 started_at 相减可得总耗时
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 记录创建时间：同时配置应用侧 default 与数据库侧 server_default=func.now()
    # 面试要点：default 保证 ORM flush 前对象已有值；server_default 兜底原生 SQL 直接插入的场景
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),  # 使用 lambda 延迟求值，避免类定义时刻时间被写死
        server_default=func.now(),  # 数据库服务端默认使用当前事务时间
    )

    # 调试友好字符串表示：展示被测图版本与当前执行状态
    def __repr__(self) -> str:
        # 返回版本与状态摘要
        return f"<EvalRun {self.graph_version} [{self.status}]>"


# 单个评测用例执行结果表：作为 EvaluationRun 与 EvaluationCase 之间的执行明细关联表
class EvaluationResult(Base):
    """单个评测用例的执行结果"""

    # 映射数据库表名 evaluation_results
    __tablename__ = "evaluation_results"

    # 主键 ID：单条结果记录唯一标识
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    # 外键关联到所属的批量执行 EvaluationRun，建索引以加速“查看某次评测的全部明细”
    eval_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("evaluation_runs.id"), nullable=False, index=True
    )
    # 外键关联到具体被测用例 EvaluationCase，便于跨多次 Run 追踪单个用例的通过历史
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("evaluation_cases.id"), nullable=False
    )
    # passed: 是否通过
    # 布尔字段便于快速筛选与统计通过数，默认 False 遵循“默认不通过（fail-closed）”原则
    passed: Mapped[bool] = mapped_column(default=False)
    # verdict: "pass" | "fail" | "error"
    # 细粒度判定结果（也包含 "skipped"），区分“逻辑不达标(fail)”与“系统报错(error)”或“未执行(skipped)”
    verdict: Mapped[str] = mapped_column(String(32), nullable=False)
    # score: 评分 (0-1)
    # 连续分值支持部分得分（例如多条检查项通过部分），默认 0.0
    score: Mapped[float] = mapped_column(default=0.0)
    # details: 详细评测数据
    # {"checks": [...], "missing_evidence": [...], "confidence": 0.95}
    # 保存逐项核验明细与证据，方便人工复盘失败原因
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    # usage: 资源用量
    # 记录本次用例消耗的 token 数、耗时（ms）、修复轮数等成本指标，支撑成本-效果权衡分析
    usage: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    # error_message: 执行错误
    # 当执行器抛异常时记录异常类型与消息，正常执行时为 None
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # run_id: 关联的 Run（如果评测触发了实际执行）
    # 可选外键指向主业务 runs.id：把评测结果与完整 Agent 执行轨迹（RunEvent/产物）串联起来便于排障
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id"), nullable=True
    )
    # 结果写入时间（带时区 UTC），同时兼顾 ORM 应用层默认值与数据库服务端默认值
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),  # 应用层生成 UTC 当前时间
        server_default=func.now(),  # 数据库层兜底默认值
    )

    # 调试友好字符串表示：直观展示 PASS/FAIL 与数值得分
    def __repr__(self) -> str:
        # 根据布尔值 passed 输出 PASS 或 FAIL，并附带 score
        return f"<EvalResult {'PASS' if self.passed else 'FAIL'} score={self.score}>"
