"""
初始数据库迁移: 创建所有核心表 ────────────────────────────────

Revision ID: 0001_initial
Create Date: 2026-10-26

此迁移创建 RepoForge 的所有核心表:
- repositories: 仓库聚合根
- repository_revisions: 索引版本
- files, symbols, symbol_edges, code_chunks: 代码索引
- tasks: 用户任务
- runs: 运行记录
- background_tasks: Celery 任务投影
- node_executions: 节点执行记录
- run_events: 运行事件审计
- tool_calls: 工具调用审计
- approvals: 审批记录
- artifacts: 产物
- outbox_messages: 事务发件箱
- memories: 正式记忆
- memory_candidates: 记忆候选
- memory_usage: 记忆使用记录
- evaluation_suites, evaluation_cases, evaluation_runs, evaluation_results: 评测
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from pgvector.sqlalchemy import Vector

# revision identifiers
revision: str = "0001_initial"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """升级: 创建所有表和索引"""

    # ── 启用扩展 ──────────────────────────────────────────
    # pgvector: 向量存储和检索
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    # uuid-ossp: UUID 生成函数（备用）
    op.execute('CREATE EXTENSION IF NOT EXISTS "uuid-ossp"')

    # ── 仓库表 ────────────────────────────────────────────

    op.create_table(
        "repositories",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "owner_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=False, index=True
        ),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("source_path", sa.String(1024), nullable=False),
        sa.Column("default_branch", sa.String(255), default="main"),
        sa.Column(
            "status",
            sa.Enum(
                "registered",
                "indexing",
                "indexed",
                "index_failed",
                name="repository_status",
                create_type=True,
            ),
            default="registered",
        ),
        sa.Column("active_revision_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("remote_url", sa.String(1024), nullable=True),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column("language", sa.String(64), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )

    op.create_table(
        "repository_revisions",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "owner_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=False, index=True
        ),
        sa.Column(
            "repository_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("repositories.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("commit_sha", sa.String(64), nullable=False),
        sa.Column("parser_version", sa.String(32), nullable=False),
        sa.Column("embedding_model", sa.String(128), nullable=False),
        sa.Column("embedding_dim", sa.Integer, nullable=False),
        sa.Column("file_count", sa.Integer, default=0),
        sa.Column("symbol_count", sa.Integer, default=0),
        sa.Column("chunk_count", sa.Integer, default=0),
        sa.Column("indexed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint(
            "repository_id", "commit_sha", "parser_version", name="uq_revision_commit"
        ),
    )

    op.create_table(
        "files",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "revision_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("repository_revisions.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("path", sa.String(1024), nullable=False),
        sa.Column("language", sa.String(64), nullable=True),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("size", sa.Integer, default=0),
        sa.Column("is_binary", sa.Boolean, default=False),
        sa.UniqueConstraint("revision_id", "path"),
    )

    op.create_table(
        "symbols",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "revision_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("repository_revisions.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("file_path", sa.String(1024), nullable=False),
        sa.Column(
            "kind",
            sa.Enum(
                "function",
                "method",
                "class",
                "variable",
                "import",
                "module",
                name="symbol_kind",
                create_type=True,
            ),
            nullable=False,
        ),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("qualified_name", sa.String(1024), nullable=False),
        sa.Column("span", sa.Text, nullable=False),
        sa.Column("signature", sa.Text, nullable=True),
        sa.Column("docstring", sa.Text, nullable=True),
    )

    op.create_table(
        "symbol_edges",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "revision_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("repository_revisions.id"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "source_symbol_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("symbols.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("target_key", sa.String(1024), nullable=False),
        sa.Column(
            "edge_type",
            sa.Enum(
                "defines",
                "references",
                "calls",
                "inherits",
                "imports",
                name="edge_type",
                create_type=True,
            ),
            nullable=False,
        ),
        sa.UniqueConstraint("revision_id", "source_symbol_id", "target_key", "edge_type"),
    )

    op.create_table(
        "code_chunks",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "revision_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("repository_revisions.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("file_path", sa.String(1024), nullable=False),
        sa.Column(
            "symbol_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("symbols.id"),
            nullable=True,
        ),
        sa.Column("chunk_type", sa.String(64), nullable=False),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("token_count", sa.Integer, default=0),
        sa.Column("embedding", Vector(1536), nullable=True),
        sa.Column("start_line", sa.Integer, nullable=False),
        sa.Column("end_line", sa.Integer, nullable=False),
    )

    # ── 任务和运行表 ──────────────────────────────────────

    op.create_table(
        "tasks",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "owner_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=False, index=True
        ),
        sa.Column(
            "repository_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("repositories.id"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "task_type",
            sa.Enum(
                "code_question", "bug_fix", "small_feature", name="task_type", create_type=True
            ),
            nullable=False,
        ),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("request", sa.Text, nullable=False),
        sa.Column("constraints", sa.dialects.postgresql.JSONB, default=dict),
        sa.Column(
            "status",
            sa.Enum(
                "open",
                "in_progress",
                "completed",
                "cancelled",
                name="task_status",
                create_type=True,
            ),
            default="open",
        ),
        sa.Column("priority", sa.Integer, default=0),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )

    op.create_table(
        "runs",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "owner_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=False, index=True
        ),
        sa.Column(
            "task_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tasks.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("graph_key", sa.String(128), nullable=False),
        sa.Column("graph_version", sa.String(32), nullable=False, default="1"),
        sa.Column("langgraph_thread_id", sa.String(255), nullable=False, default=""),
        sa.Column(
            "status",
            sa.Enum(
                "queued",
                "running",
                "waiting_approval",
                "paused",
                "succeeded",
                "failed",
                "cancelled",
                name="run_status",
                create_type=True,
            ),
            default="queued",
        ),
        sa.Column("mode", sa.String(64), nullable=False, default="bug_fix"),
        sa.Column("base_revision", sa.String(64), nullable=True),
        sa.Column("budgets", sa.dialects.postgresql.JSONB, default=dict),
        sa.Column("usage", sa.dialects.postgresql.JSONB, default=dict),
        sa.Column("error_message", sa.Text, nullable=True),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer, default=1),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )

    op.create_table(
        "background_tasks",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "run_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("runs.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("celery_task_id", sa.String(255), nullable=False),
        sa.Column("kind", sa.String(64), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "pending",
                "running",
                "succeeded",
                "failed",
                "retrying",
                name="bg_task_status",
                create_type=True,
            ),
            default="pending",
        ),
        sa.Column("attempts", sa.Integer, default=0),
        sa.Column("max_attempts", sa.Integer, default=3),
        sa.Column("last_error", sa.Text, nullable=True),
    )

    op.create_table(
        "node_executions",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "run_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("runs.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("node_key", sa.String(128), nullable=False),
        sa.Column("node_label", sa.String(256), nullable=False),
        sa.Column("attempt_no", sa.Integer, default=1),
        sa.Column(
            "status",
            sa.Enum(
                "pending",
                "ready",
                "running",
                "succeeded",
                "failed",
                "skipped",
                "waiting",
                name="node_status",
                create_type=True,
            ),
            default="pending",
        ),
        sa.Column("input_ref", sa.String(255), nullable=True),
        sa.Column("output_ref", sa.String(255), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_ms", sa.Integer, nullable=True),
        sa.Column("token_usage", sa.Integer, nullable=True),
        sa.Column("error_message", sa.Text, nullable=True),
    )

    op.create_table(
        "run_events",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "run_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("runs.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("seq", sa.BIGINT, nullable=False),
        sa.Column("event_type", sa.String(128), nullable=False),
        sa.Column("payload", sa.dialects.postgresql.JSONB, default=dict),
        sa.Column("visibility", sa.String(32), default="user"),
        sa.Column("schema_version", sa.Integer, default=1),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("run_id", "seq", name="uq_run_event_seq"),
    )

    op.create_table(
        "tool_calls",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "run_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("runs.id"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "node_execution_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("node_executions.id"),
            nullable=True,
        ),
        sa.Column("tool_name", sa.String(255), nullable=False),
        sa.Column("risk", sa.String(32), nullable=False),
        sa.Column("args_redacted", sa.dialects.postgresql.JSONB, default=dict),
        sa.Column(
            "status",
            sa.Enum(
                "pending",
                "running",
                "succeeded",
                "failed",
                "rejected",
                name="tool_call_status",
                create_type=True,
            ),
            default="pending",
        ),
        sa.Column("result_summary", sa.Text, nullable=True),
        sa.Column("duration_ms", sa.Integer, nullable=True),
        sa.Column("idempotency_key", sa.String(255), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "approvals",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "run_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("runs.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("action_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("action_description", sa.Text, nullable=False),
        sa.Column("risk_level", sa.String(32), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "pending",
                "approved",
                "rejected",
                "expired",
                name="approval_status",
                create_type=True,
            ),
            default="pending",
        ),
        sa.Column("requested_by", sa.String(128), nullable=False),
        sa.Column("decided_by", sa.String(128), nullable=True),
        sa.Column("decision_reason", sa.Text, nullable=True),
        sa.Column("scope_json", sa.dialects.postgresql.JSONB, nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "artifacts",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "run_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("runs.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("artifact_type", sa.String(64), nullable=False),
        sa.Column("uri", sa.String(1024), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.Integer, default=0),
        sa.Column("metadata", sa.dialects.postgresql.JSONB, default=dict),
    )

    # ── 发件箱 ────────────────────────────────────────────

    op.create_table(
        "outbox_messages",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("topic", sa.String(128), nullable=False, index=True),
        sa.Column("key", sa.String(255), nullable=False),
        sa.Column("payload", sa.dialects.postgresql.JSONB, default=dict),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )

    # ── 记忆表 ────────────────────────────────────────────

    op.create_table(
        "memories",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "owner_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=False, index=True
        ),
        sa.Column("scope_type", sa.String(32), nullable=False),
        sa.Column("scope_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("repository_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "memory_type",
            sa.Enum(
                "episodic",
                "semantic",
                "procedural",
                "preference",
                name="memory_type",
                create_type=True,
            ),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "active",
                "superseded",
                "invalidated",
                "deleted",
                name="memory_status",
                create_type=True,
            ),
            default="active",
        ),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("normalized_key", sa.String(512), nullable=True),
        sa.Column("tags", sa.dialects.postgresql.JSONB, default=list),
        sa.Column("embedding", Vector(1536), nullable=True),
        sa.Column("embedding_model", sa.String(128), nullable=True),
        sa.Column("confidence", sa.Float, default=0.5),
        sa.Column("importance", sa.Float, default=0.5),
        sa.Column("evidence_count", sa.Integer, default=0),
        sa.Column("positive_feedback", sa.Integer, default=0),
        sa.Column("negative_feedback", sa.Integer, default=0),
        sa.Column("valid_from_revision", sa.String(64), nullable=True),
        sa.Column("valid_until_revision", sa.String(64), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_accessed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("access_count", sa.Integer, default=0),
        sa.Column(
            "supersedes_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("memories.id"),
            nullable=True,
        ),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("schema_version", sa.Integer, default=1),
        sa.Column("created_by", sa.String(32), nullable=False, default="system"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "memory_candidates",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "owner_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=False, index=True
        ),
        sa.Column(
            "run_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("runs.id"),
            nullable=False,
        ),
        sa.Column("node_execution_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("scope_type", sa.String(32), nullable=False),
        sa.Column("scope_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("repository_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "proposed_type",
            sa.Enum(
                "episodic",
                "semantic",
                "procedural",
                "preference",
                name="memory_type",
                create_type=False,
            ),
            nullable=False,
        ),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("normalized_key", sa.String(512), nullable=True),
        sa.Column("confidence", sa.Float, default=0.5),
        sa.Column("extraction_reason", sa.Text, nullable=True),
        sa.Column("evidence_refs", sa.dialects.postgresql.JSONB, default=list),
        sa.Column(
            "status",
            sa.Enum(
                "proposed",
                "validating",
                "promoted",
                "rejected",
                "needs_human",
                name="candidate_status",
                create_type=True,
            ),
            default="proposed",
        ),
        sa.Column("duplicate_of", sa.dialects.postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("conflicts_with", sa.dialects.postgresql.JSONB, default=list),
        sa.Column("review_notes", sa.Text, nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "memory_usage",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "memory_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("memories.id"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "run_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("runs.id"),
            nullable=False,
        ),
        sa.Column("node_execution_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("retrieval_rank", sa.Integer, nullable=True),
        sa.Column("retrieval_score", sa.Float, nullable=True),
        sa.Column("included_in_context", sa.Boolean, default=False),
        sa.Column("cited_in_output", sa.Boolean, default=False),
        sa.Column("usefulness_feedback", sa.Integer, nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )

    # ── 评测表 ────────────────────────────────────────────

    op.create_table(
        "evaluation_suites",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "owner_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=False, index=True
        ),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column("metrics", sa.dialects.postgresql.JSONB, default=list),
        sa.Column("case_count", sa.Integer, default=0),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )

    op.create_table(
        "evaluation_cases",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "suite_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("evaluation_suites.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("task_type", sa.String(64), nullable=False),
        sa.Column("task_request", sa.Text, nullable=False),
        sa.Column("golden_standard", sa.dialects.postgresql.JSONB, default=dict),
        sa.Column("constraints", sa.dialects.postgresql.JSONB, default=dict),
        sa.Column("expected_verdict", sa.String(32), nullable=True),
        sa.Column("order", sa.Integer, default=0),
    )

    op.create_table(
        "evaluation_runs",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "suite_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("evaluation_suites.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("graph_version", sa.String(64), nullable=False),
        sa.Column("prompt_version", sa.String(64), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "pending",
                "running",
                "completed",
                "failed",
                name="eval_run_status",
                create_type=True,
            ),
            default="pending",
        ),
        sa.Column("summary", sa.dialects.postgresql.JSONB, default=dict),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )

    op.create_table(
        "evaluation_results",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "eval_run_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("evaluation_runs.id"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "case_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("evaluation_cases.id"),
            nullable=False,
        ),
        sa.Column("passed", sa.Boolean, default=False),
        sa.Column("verdict", sa.String(32), nullable=False),
        sa.Column("score", sa.Float, default=0.0),
        sa.Column("details", sa.dialects.postgresql.JSONB, default=dict),
        sa.Column("usage", sa.dialects.postgresql.JSONB, default=dict),
        sa.Column("error_message", sa.Text, nullable=True),
        sa.Column(
            "run_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("runs.id"),
            nullable=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )

    # ── 核心索引 ──────────────────────────────────────────

    # 运行事件光标查询
    op.create_index("ix_run_events_cursor", "run_events", ["run_id", sa.text("seq ASC")])

    # 记忆作用域过滤
    op.create_index(
        "ix_memories_scope",
        "memories",
        ["owner_id", "scope_type", "scope_id", "status"],
    )
    op.create_index(
        "ix_memories_repo_type",
        "memories",
        ["repository_id", "memory_type", "status"],
    )

    # 符号按全限定名搜索
    op.create_index("ix_symbols_qualified_name", "symbols", ["revision_id", "qualified_name"])

    # 代码块向量索引（先用 exact search，数据量上去后再建 HNSW）
    # op.create_index(
    #     "ix_code_chunks_embedding_hnsw",
    #     "code_chunks",
    #     ["embedding"],
    #     postgresql_using="hnsw",
    #     postgresql_with={"m": 16, "ef_construction": 200},
    #     postgresql_ops={"embedding": "vector_cosine_ops"},
    # )


def downgrade() -> None:
    """降级: 删除所有表"""

    op.drop_table("evaluation_results")
    op.drop_table("evaluation_runs")
    op.drop_table("evaluation_cases")
    op.drop_table("evaluation_suites")
    op.drop_table("memory_usage")
    op.drop_table("memory_candidates")
    op.drop_table("memories")
    op.drop_table("outbox_messages")
    op.drop_table("artifacts")
    op.drop_table("approvals")
    op.drop_table("tool_calls")
    op.drop_table("run_events")
    op.drop_table("node_executions")
    op.drop_table("background_tasks")
    op.drop_table("runs")
    op.drop_table("tasks")
    op.drop_table("code_chunks")
    op.drop_table("symbol_edges")
    op.drop_table("symbols")
    op.drop_table("files")
    op.drop_table("repository_revisions")
    op.drop_table("repositories")

    # 删除枚举类型
    for enum_name in [
        "eval_run_status",
        "candidate_status",
        "memory_status",
        "memory_type",
        "approval_status",
        "tool_call_status",
        "node_status",
        "bg_task_status",
        "run_status",
        "task_status",
        "task_type",
        "edge_type",
        "symbol_kind",
        "repository_status",
    ]:
        op.execute(f"DROP TYPE IF EXISTS {enum_name}")

    # 不删除扩展（可能有其他应用共享）
    # op.execute("DROP EXTENSION IF EXISTS vector")
    # op.execute('DROP EXTENSION IF EXISTS "uuid-ossp"')
