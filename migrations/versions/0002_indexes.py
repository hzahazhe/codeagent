"""补齐审批时间戳与检索索引

Revision ID: 0002_indexes
Revises: 0001_initial

为什么要这个迁移？

1. **approvals 缺少 created_at / updated_at**
   ORM 的 Approval 现在继承 TimestampMixin（前端要按时间倒序展示审批列表），
   但 0001 建表时没有这两列。不同步的话，一查审批就报
   "column approvals.created_at does not exist"。

2. **代码全文检索没有索引**
   HybridRetrievalEngine 用 `to_tsvector('simple', text)` 做词汇召回，
   没有 GIN 索引时每查一次都全表扫描，代码库一大就卡住。

3. **向量检索没有索引**
   pgvector 的余弦距离查询默认是精确扫描。加 HNSW 索引后
   变成近似最近邻，速度提升一个数量级。
   用 DO 块包起来是因为：如果 pgvector 版本不支持 HNSW，
   我们宁可"少一个索引"，也不能让整个迁移失败。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_indexes"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ── 1. approvals 时间戳 ──────────────────────────────
    op.add_column(
        "approvals",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.add_column(
        "approvals",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index("ix_approvals_status", "approvals", ["status"])

    # ── 2. 代码全文检索索引（GIN）───────────────────────
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_code_chunks_fts
        ON code_chunks
        USING gin (to_tsvector('simple', text))
        """
    )

    # ── 3. 向量索引（HNSW，余弦距离）────────────────────
    op.execute(
        """
        DO $$
        BEGIN
            CREATE INDEX IF NOT EXISTS ix_code_chunks_embedding_hnsw
            ON code_chunks
            USING hnsw (embedding vector_cosine_ops);
        EXCEPTION WHEN OTHERS THEN
            -- pgvector 版本过旧或索引参数不支持时跳过，检索仍可工作（精确扫描）
            RAISE NOTICE 'skip hnsw index: %', SQLERRM;
        END
        $$
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_code_chunks_embedding_hnsw")
    op.execute("DROP INDEX IF EXISTS ix_code_chunks_fts")
    op.drop_index("ix_approvals_status", table_name="approvals")
    op.drop_column("approvals", "updated_at")
    op.drop_column("approvals", "created_at")
