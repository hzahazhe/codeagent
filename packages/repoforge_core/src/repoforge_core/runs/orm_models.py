"""
Task/Run/Event ORM 模型 ────────────────────────────────────────

Task（任务）: 用户提交的目标（"修复这个 Bug"、"回答这个问题"）
Run（运行）: 一次具体的执行过程，一个 Task 可以有多次 Run
RunEvent（事件）: 执行过程中产生的不可篡改的审计记录

Task 与 Run 的关系:
  Task 1──* Run 1──* RunEvent
                 ├──* NodeExecution
                 ├──* ToolCall
                 └──* Approval

核心设计原则:
- RunEvent 是追加式（append-only），不可更新和删除
- 所有状态迁移由 RunStateMachine 验证
- seq（事件序号）在同一事务中分配，保证连续递增
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import BIGINT, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from repoforge_core.shared.infrastructure.orm_base import (
    Base,
    OwnerMixin,
    TimestampMixin,
    new_uuid7,
    pg_enum,
)

# ═════════════════════════════════════════════════════════════════
# Task（任务）
# ═════════════════════════════════════════════════════════════════


class TaskType(StrEnum):
    """任务类型"""

    CODE_QUESTION = "code_question"  # 代码问答
    BUG_FIX = "bug_fix"  # Bug 修复
    SMALL_FEATURE = "small_feature"  # 小功能开发


class TaskStatus(StrEnum):
    """任务状态"""

    OPEN = "open"  # 已创建
    IN_PROGRESS = "in_progress"  # 有 Run 正在执行
    COMPLETED = "completed"  # 已完成
    CANCELLED = "cancelled"  # 已取消


class Task(Base, OwnerMixin, TimestampMixin):
    """用户提交的任务（最重要的一张业务表）。"""

    __tablename__ = "tasks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("repositories.id"), nullable=False, index=True
    )
    # type: 任务类型（问答/修 Bug/加功能，严格对齐 PG 枚举 task_type 与小写值）
    task_type: Mapped[TaskType] = mapped_column(pg_enum(TaskType, "task_type"), nullable=False)
    # title: 任务标题
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    # request: 任务详细描述（自由文本，用户的自然语言输入）
    request: Mapped[str] = mapped_column(Text, nullable=False)
    # constraints: JSON 格式的约束条件
    # 例如: {"max_files_to_modify": 3, "must_not_change": ["config.py"], ...}
    constraints: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    # status: 任务状态（严格对齐 PG 枚举 task_status 与小写值）
    status: Mapped[TaskStatus] = mapped_column(
        pg_enum(TaskStatus, "task_status"), default=TaskStatus.OPEN
    )
    # priority: 优先级（可选，MVP 不强制要求）
    priority: Mapped[int] = mapped_column(Integer, default=0)

    def __repr__(self) -> str:
        return f"<Task {self.task_type}:{self.title[:30]}>"


# ═════════════════════════════════════════════════════════════════
# Run（运行）
# ═════════════════════════════════════════════════════════════════


class RunStatus(StrEnum):
    """Run 状态机状态"""

    QUEUED = "queued"  # 已入队，等待 Worker 取走
    RUNNING = "running"  # 正在执行
    WAITING_APPROVAL = "waiting_approval"  # 等待用户批准
    PAUSED = "paused"  # 用户暂停
    SUCCEEDED = "succeeded"  # 成功完成
    FAILED = "failed"  # 执行失败
    CANCELLED = "cancelled"  # 被取消


class Run(Base, OwnerMixin, TimestampMixin):
    """
    一次任务执行（Run）。

    重要概念:
    - graph_version: 执行的 Graph 模板版本号（不可变）
    - langgraph_thread_id: LangGraph 的 checkpoint thread ID（用于中断恢复）
    - budgets: 执行预算（最大 Token、最大工具调用数、最大时间等）
    """

    __tablename__ = "runs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id"), nullable=False, index=True
    )
    # graph_key: 使用的 AgentGraph 模板标识，如 "software_change_v1"
    graph_key: Mapped[str] = mapped_column(String(128), nullable=False)
    # graph_version: Graph 模板的不可变版本号
    graph_version: Mapped[str] = mapped_column(String(32), nullable=False, default="1")
    # langgraph_thread_id: LangGraph checkpoint 的 thread_id，用于断点恢复
    langgraph_thread_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # status: 当前状态（严格对齐 PG 枚举 run_status 与小写值）
    status: Mapped[RunStatus] = mapped_column(
        pg_enum(RunStatus, "run_status"), default=RunStatus.QUEUED
    )
    # mode: 执行模式（与任务类型对应）
    mode: Mapped[str] = mapped_column(String(64), nullable=False, default="bug_fix")
    # base_revision: 代码基准 commit（用于工作区 checkout）
    base_revision: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # budgets: JSON 格式的预算配置
    # {"max_model_tokens": 120000, "max_tool_calls": 80, "max_wall_time_seconds": 1800, ...}
    budgets: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    # usage: JSON 格式的实际用量（实时更新）
    # {"tokens_used": 45000, "tool_calls": 25, "cost_usd": 1.23, ...}
    usage: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    # error_message: 失败时的错误信息
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # cancel_requested_at: 用户请求取消的时间戳
    cancel_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # version: optimistic concurrency control（乐观锁版本号）
    version: Mapped[int] = mapped_column(Integer, default=1)
    # lease_owner: 当前持有租约的 Worker 标识（NULL = 无租约）
    # 设计文档 §20.2：Run 由一个 Worker 持有短期租约，避免多 Worker 并发执行
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # lease_expires_at: 租约到期时间（UTC）
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<Run {self.id} [{self.status}]>"


# ═════════════════════════════════════════════════════════════════
# BackgroundTask（Celery 任务投影）
# ═════════════════════════════════════════════════════════════════


class BackgroundTaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    RETRYING = "retrying"


class BackgroundTask(Base):
    """
    Celery 任务在数据库中的业务投影。

    Celery 自己的 result backend 只保留短期运维信息，
    这条记录是面向产品的——用户可以查到"为什么我的 Run 没跑？"
    """

    __tablename__ = "background_tasks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id"), nullable=False, index=True
    )
    # celery_task_id: Celery task ID（与 outbox id 相同，保证幂等）
    celery_task_id: Mapped[str] = mapped_column(String(255), nullable=False)
    # kind: "run_graph" | "index_repository" | "run_evaluation" | "maintenance"
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[BackgroundTaskStatus] = mapped_column(
        pg_enum(BackgroundTaskStatus, "bg_task_status"), default=BackgroundTaskStatus.PENDING
    )
    # attempts: 已尝试次数
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    # max_attempts: 最大重试次数
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    # last_error: 最近一次错误信息
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    def __repr__(self) -> str:
        return f"<BgTask {self.kind} [{self.status}]>"


# ═════════════════════════════════════════════════════════════════
# NodeExecution（节点执行记录）
# ═════════════════════════════════════════════════════════════════


class NodeStatus(StrEnum):
    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    WAITING = "waiting"  # 等待人工审批


class NodeExecution(Base):
    """
    Graph 中单个节点的执行记录。

    每次重试创建新 attempt_no，不覆盖旧记录（不可篡改审计）。
    """

    __tablename__ = "node_executions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id"), nullable=False, index=True
    )
    # node_key: Graph 中的节点标识，如 "research_agent"
    node_key: Mapped[str] = mapped_column(String(128), nullable=False)
    # node_label: 人类可读的节点名称，如 "研究 Agent"
    node_label: Mapped[str] = mapped_column(String(256), nullable=False)
    # attempt_no: 节点重试次数（第几次尝试）
    attempt_no: Mapped[int] = mapped_column(Integer, default=1)
    # status: 节点当前状态（严格对齐 PG 枚举 node_status 与小写值）
    status: Mapped[NodeStatus] = mapped_column(
        pg_enum(NodeStatus, "node_status"), default=NodeStatus.PENDING
    )
    # input_ref: 输入 artifact ID（大内容存 artifact）
    input_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # output_ref: 输出 artifact ID
    output_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # 时间信息
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # duration_ms: 执行耗时（毫秒）
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # token_usage: 该节点消耗的 token 数
    token_usage: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # error_message: 失败时的错误信息
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    def __repr__(self) -> str:
        return f"<NodeExec {self.node_key} [{self.status}] att={self.attempt_no}>"


# ═════════════════════════════════════════════════════════════════
# RunEvent（运行事件——追加式审计日志）
# ═════════════════════════════════════════════════════════════════


class RunEvent(Base):
    """
    运行事件——Run 执行过程中产生的不可篡改事件记录。

    这是系统的"审计总线":
    - 每个事件有唯一的 (run_id, seq) 组合
    - seq 在同一事务中递增分配
    - 事件不可更新或删除（append-only）
    - SSE 客户端断线后按 seq 补读
    - payload 只保存小量和可审计数据，大内容写 Artifact

    事件类型包括:
    - lifecycle: run.started, run.completed, ...
    - node: node.started, node.output.delta, ...
    - tool: tool.requested, tool.completed, ...
    - approval: approval.requested, approval.decided
    - artifact: artifact.created
    - usage: usage.updated
    - warning: run.warning
    """

    __tablename__ = "run_events"
    __table_args__ = (UniqueConstraint("run_id", "seq", name="uq_run_event_seq"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id"), nullable=False, index=True
    )
    # seq: 事件序号（在 Run 范围内单调递增）
    seq: Mapped[int] = mapped_column(BIGINT, nullable=False)
    # type: 事件类型字符串，如 "node.started"
    event_type: Mapped[str] = mapped_column(String(128), nullable=False)
    # payload: 事件数据（JSONB），仅存元数据和小数据
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    # visibility: "user"（用户可见）| "system"（仅系统/调试可见）
    visibility: Mapped[str] = mapped_column(String(32), default="user")
    # schema_version: 事件 schema 版本号
    schema_version: Mapped[int] = mapped_column(Integer, default=1)
    # created_at: 事件时间戳（UTC）
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
    )

    def __repr__(self) -> str:
        return f"<RunEvent [{self.seq}] {self.event_type}>"


# ═════════════════════════════════════════════════════════════════
# ToolCall（工具调用记录）
# ═════════════════════════════════════════════════════════════════


class ToolCallStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    REJECTED = "rejected"


class ToolCall(Base):
    """工具调用审计记录"""

    __tablename__ = "tool_calls"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id"), nullable=False, index=True
    )
    node_execution_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("node_executions.id"), nullable=True
    )
    # tool_name: 被调用的工具名称
    tool_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # risk: 风险等级（read/write/execute/network）
    risk: Mapped[str] = mapped_column(String(32), nullable=False)
    # args_redacted: 脱敏后的参数（敏感信息已隐藏）
    args_redacted: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    # status: 调用状态（严格对齐 PG 枚举 tool_call_status 与小写值）
    status: Mapped[ToolCallStatus] = mapped_column(
        pg_enum(ToolCallStatus, "tool_call_status"), default=ToolCallStatus.PENDING
    )
    # result_summary: 结果摘要（完整结果存 Artifact）
    result_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # duration_ms: 调用耗时
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # idempotency_key: 幂等键（防止重复执行）
    idempotency_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<ToolCall {self.tool_name} [{self.status}]>"


# ═════════════════════════════════════════════════════════════════
# Approval（审批记录）
# ═════════════════════════════════════════════════════════════════


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


class Approval(Base, TimestampMixin):
    """
    人工审批记录——所有写操作都需要经过审批。

    继承 TimestampMixin 是为了拿到 created_at：
    前端审批列表要按时间倒序，而且审计需要知道"什么时候发起的审批"。
    """

    __tablename__ = "approvals"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id"), nullable=False, index=True
    )
    # action_hash: 操作哈希（参数变了旧审批自动失效）
    action_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    # action_description: 人类可读的操作描述
    action_description: Mapped[str] = mapped_column(Text, nullable=False)
    # risk_level: 风险等级
    risk_level: Mapped[str] = mapped_column(String(32), nullable=False)
    # status: 审批状态（严格对齐 PG 枚举 approval_status 与小写值）
    status: Mapped[ApprovalStatus] = mapped_column(
        pg_enum(ApprovalStatus, "approval_status"), default=ApprovalStatus.PENDING
    )
    # requested_by: 请求方（Agent 节点标识）
    requested_by: Mapped[str] = mapped_column(String(128), nullable=False)
    # decided_by: 决定方（用户标识）
    decided_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # decision_reason: 拒绝理由（可选）
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # scope_json: JSON 审批范围（批准哪些文件/操作）
    scope_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # decided_at: 审批时间戳
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # expires_at: 审批过期时间
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<Approval [{self.status}] {self.action_hash[:8]}>"


# ═════════════════════════════════════════════════════════════════
# Artifact（产物）
# ═════════════════════════════════════════════════════════════════


class Artifact(Base):
    """
    产物——Run 过程中生成的持久化文件。

    不是直接在数据库存大文件，而是存文件的元数据和引用。
    实际文件存在 artifact_root/{run_id}/{artifact_id}.
    """

    __tablename__ = "artifacts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id"), nullable=False, index=True
    )
    # artifact_type: "plan" | "patch" | "test_report" | "review_report" | "verifier_report" | ...
    artifact_type: Mapped[str] = mapped_column(String(64), nullable=False)
    # uri: 文件存储路径（相对于 artifact_root）
    uri: Mapped[str] = mapped_column(String(1024), nullable=False)
    # sha256: 文件内容哈希
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    # size_bytes: 文件大小
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    # 额外元数据（如 mime_type, encoding 等）。
    #
    # 注意：属性名不能叫 metadata —— SQLAlchemy 的 Declarative 把
    # `metadata` 保留给 MetaData 实例（表结构注册表），同名会产生
    # SAWarning 并可能覆盖掉 Base.metadata。
    # 这里属性叫 attributes，但数据库列名仍然是 "metadata"，
    # 所以不需要改迁移脚本。
    attributes: Mapped[dict[str, Any]] = mapped_column("metadata", JSONB, default=dict)

    def __repr__(self) -> str:
        return f"<Artifact {self.artifact_type} {self.sha256[:8]}>"


# ═════════════════════════════════════════════════════════════════
# OutboxMessage（事务发件箱——可靠任务投递）
# ═════════════════════════════════════════════════════════════════


class OutboxMessage(Base):
    """
    事务发件箱消息——保证 "Run 创建" 和 "Celery 任务发布" 的原子性。

    问题: 如果先提交数据库再调用 Celery，API 可能在两步之间崩溃，
          Run 表中有一条记录但永远没有人执行。

    解决: 在同一个数据库事务中完成:
          1. INSERT runs
          2. INSERT run_events
          3. INSERT outbox_messages (topic='agent.run.requested')
          4. COMMIT
          然后 Outbox Relay 才从 outbox 读取并发布到 Celery。
    """

    __tablename__ = "outbox_messages"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid7)
    # topic: 消息主题，如 "agent.run.requested"
    topic: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    # key: 业务幂等键（通常等于 run_id）
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    # payload: JSON 消息体
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    # published_at: 发布到 Celery 的时间（NULL 表示尚未发布）
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
    )
