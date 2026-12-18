"""为 runs 表添加租约字段

Revision ID: 0003_run_lease
Revises: 0002_indexes

为什么需要？
设计文档 §20.2 要求 Run 由一个 Worker 持有短期租约，避免多个
Worker 并发执行同一个 Run。租约需要两个字段：
- lease_owner：持有租约的 Worker 标识
- lease_expires_at：租约到期时间

乐观锁版本号 version 已在 0001 建表时存在，无需新增。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_run_lease"
down_revision: str | None = "0002_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "runs",
        sa.Column("lease_owner", sa.String(128), nullable=True),
    )
    op.add_column(
        "runs",
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    # 租约查询索引：Worker 需要按"无租约或已过期"扫描可认领的 Run
    op.create_index("ix_runs_lease_owner", "runs", ["lease_owner"])


def downgrade() -> None:
    op.drop_index("ix_runs_lease_owner", table_name="runs")
    op.drop_column("runs", "lease_expires_at")
    op.drop_column("runs", "lease_owner")
