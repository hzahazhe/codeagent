"""补齐 Outbox、长期记忆与高频查询性能索引

Revision ID: 0004_performance_indexes
Revises: 0003_run_lease

为什么要这个迁移？
1. **outbox_messages 缺少未发布消息部分索引（Partial Index）**：
   Celery Beat 每 2 秒执行一次
   `SELECT ... FROM outbox_messages WHERE published_at IS NULL ORDER BY created_at LIMIT 50 FOR UPDATE SKIP LOCKED`。
   建立 `WHERE published_at IS NULL` 部分索引后，历史已发布的数百万条记录不占索引体积，
   每次扫描从 O(N) 全表扫描降至 O(log M) 索引扫描。

2. **memories 缺少全文（GIN）、向量（HNSW）与精确键索引**：
   0002 仅给 `code_chunks` 建了 FTS/HNSW 索引，遗漏了 `memories` 表。
   本迁移补齐：
   - `ix_memories_fts`：`USING gin (to_tsvector('simple', (title || ' ' || content)))`，
     与 `MemoryRetriever._route_lexical` 的字面量 `'simple'` 查询严格匹配；
   - `ix_memories_embedding_hnsw`：余弦距离 HNSW 近似最近邻索引（带异常容错以兼容旧版 pgvector）；
   - `ix_memories_owner_norm_key`：`(owner_id, normalized_key) WHERE normalized_key IS NOT NULL` 加速精确去重与 `_route_exact`。

3. **code_chunks.symbol_id 缺少索引**：
   `HybridRetrievalEngine._symbol_search` 批量执行 `WHERE symbol_id IN (...)` 反查关联代码块，
   补齐非空部分索引避免大仓顺序扫描。

4. **runs 高频列表查询复合索引**：
   支撑按 `task_id` 与按 `status` 倒序分页查询（`ORDER BY created_at DESC`）。
"""

from collections.abc import Sequence

from alembic import op

# 迁移版本号：接在 0003_run_lease 之后
revision: str = "0004_performance_indexes"
down_revision: str | None = "0003_run_lease"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """升级：创建高频查询所需的 Partial Index / GIN / HNSW / 复合 B-Tree 索引。"""
    # ── 1. Outbox 未发布消息部分索引（每 2 秒高频轮询核心优化）──
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_outbox_messages_unpublished
        ON outbox_messages (created_at ASC)
        WHERE published_at IS NULL
        """
    )

    # ── 2. 长期记忆表（memories）全文、向量与精确去重索引 ──
    # 表达式必须与 memory/retrieval.py 中 `to_tsvector('simple', title || ' ' || content)` 完全一致
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_memories_fts
        ON memories
        USING gin (to_tsvector('simple', (title || ' ' || content)))
        """
    )
    # 长期记忆语义向量 HNSW 索引（若 pgvector 版本过低则跳过，退化为精确扫描而不阻塞迁移）
    op.execute(
        """
        DO $$
        BEGIN
            CREATE INDEX IF NOT EXISTS ix_memories_embedding_hnsw
            ON memories
            USING hnsw (embedding vector_cosine_ops);
        EXCEPTION WHEN OTHERS THEN
            RAISE NOTICE 'skip memories hnsw index: %', SQLERRM;
        END
        $$
        """
    )
    # 加速 MemoryRetriever._route_exact 与 MemoryPromoter 同键冲突/演化链查询
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_memories_owner_norm_key
        ON memories (owner_id, normalized_key)
        WHERE normalized_key IS NOT NULL
        """
    )

    # ── 3. 代码块按符号 ID 批量反查索引 ──
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_code_chunks_symbol_id
        ON code_chunks (symbol_id)
        WHERE symbol_id IS NOT NULL
        """
    )

    # ── 4. Run 列表页高频复合索引（按任务/状态倒序分页）──
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_runs_task_created
        ON runs (task_id, created_at DESC)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_runs_status_created
        ON runs (status, created_at DESC)
        """
    )


def downgrade() -> None:
    """降级：按逆序清理本迁移创建的全部索引。"""
    op.execute("DROP INDEX IF EXISTS ix_runs_status_created")
    op.execute("DROP INDEX IF EXISTS ix_runs_task_created")
    op.execute("DROP INDEX IF EXISTS ix_code_chunks_symbol_id")
    op.execute("DROP INDEX IF EXISTS ix_memories_owner_norm_key")
    op.execute("DROP INDEX IF EXISTS ix_memories_embedding_hnsw")
    op.execute("DROP INDEX IF EXISTS ix_memories_fts")
    op.execute("DROP INDEX IF EXISTS ix_outbox_messages_unpublished")
