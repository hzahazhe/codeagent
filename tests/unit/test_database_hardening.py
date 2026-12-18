"""
数据库层生产加固回归测试 ────────────────────────────────────────

锁死数据库层的 6 项核心不变量，防止接入真实 PostgreSQL + Celery 后踩坑：
1. ORM 全部 15 个 Enum 列的类型名与枚举值与 `0001_initial.py` 100% 一致（蛇形类型名 + 小写 `.value`）；
2. 代码检索与记忆检索的 `to_tsvector('simple', ...)` 编译为 SQL 字面量而非绑定参数，确保命中 GIN 索引；
3. `database.py` 连接池开启 `pool_pre_ping` / `pool_recycle`，Worker 支持 `NullPool` 且 `_run_async` 跨 Loop 自动 dispose；
4. `RunEventPublisher` 在多智能体并发 `emit_raw()` 时 `seq` 严格递增不碰撞，且遇 `IntegrityError` 自动重查重试；
5. Worker `_claim_run()` 原子 CAS 抢占与 `_transition()` 乐观锁版本递增/租约释放；
6. Alembic 迁移链 `0001 -> 0002 -> 0003 -> 0004` 线性完整，无断链与多头分叉。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

from repoforge_core.shared.infrastructure.database import create_db_engine
from repoforge_core.shared.infrastructure.orm_metadata import metadata


# ── 1. ORM 15 个 Enum 列与 Alembic 0001_initial.py 严格对齐 ──────────


def test_orm_enums_match_alembic_initial_migration() -> None:
    """防止 ORM 发送大写成员名或无下划线类型名导致真实 PostgreSQL 报错。"""
    expected: dict[tuple[str, str], tuple[str, list[str]]] = {
        ("repositories", "status"): (
            "repository_status",
            ["registered", "indexing", "indexed", "index_failed"],
        ),
        ("symbols", "kind"): (
            "symbol_kind",
            ["function", "method", "class", "variable", "import", "module"],
        ),
        ("symbol_edges", "edge_type"): (
            "edge_type",
            ["defines", "references", "calls", "inherits", "imports"],
        ),
        ("tasks", "task_type"): (
            "task_type",
            ["code_question", "bug_fix", "small_feature"],
        ),
        ("tasks", "status"): (
            "task_status",
            ["open", "in_progress", "completed", "cancelled"],
        ),
        ("runs", "status"): (
            "run_status",
            ["queued", "running", "waiting_approval", "paused", "succeeded", "failed", "cancelled"],
        ),
        ("background_tasks", "status"): (
            "bg_task_status",
            ["pending", "running", "succeeded", "failed", "retrying"],
        ),
        ("node_executions", "status"): (
            "node_status",
            ["pending", "ready", "running", "succeeded", "failed", "skipped", "waiting"],
        ),
        ("tool_calls", "status"): (
            "tool_call_status",
            ["pending", "running", "succeeded", "failed", "rejected"],
        ),
        ("approvals", "status"): (
            "approval_status",
            ["pending", "approved", "rejected", "expired"],
        ),
        ("memories", "memory_type"): (
            "memory_type",
            ["episodic", "semantic", "procedural", "preference"],
        ),
        ("memories", "status"): (
            "memory_status",
            ["active", "superseded", "invalidated", "deleted"],
        ),
        ("memory_candidates", "proposed_type"): (
            "memory_type",
            ["episodic", "semantic", "procedural", "preference"],
        ),
        ("memory_candidates", "status"): (
            "candidate_status",
            ["proposed", "validating", "promoted", "rejected", "needs_human"],
        ),
        ("evaluation_runs", "status"): (
            "eval_run_status",
            ["pending", "running", "completed", "failed"],
        ),
    }

    found: dict[tuple[str, str], sa.Enum] = {}
    for table_name, table in metadata.tables.items():
        for col in table.columns:
            if isinstance(col.type, sa.Enum):
                found[(table_name, col.name)] = col.type

    assert set(found.keys()) == set(expected.keys())
    for key, (pg_type_name, pg_values) in expected.items():
        enum_type = found[key]
        assert enum_type.name == pg_type_name, f"{key}: expected {pg_type_name}, got {enum_type.name}"
        assert list(enum_type.enums) == pg_values, f"{key}: expected {pg_values}, got {enum_type.enums}"

    # memory_candidates.proposed_type 复用 memories.memory_type，不能重复建类型
    assert found[("memory_candidates", "proposed_type")].create_type is False


# ── 2. 全文检索 SQL 必须使用 'simple' 字面量以命中表达式 GIN 索引 ──


async def test_fts_queries_use_literal_simple_for_gin_index() -> None:
    """校验检索器发出的 PostgreSQL SQL 使用字面量 'simple' 而非绑定参数。"""
    from repoforge_core.memory.models import MemoryQuery
    from repoforge_core.memory.retrieval import MemoryRetriever
    from repoforge_core.retrieval.engine import HybridRetrievalEngine, RetrievalRequest

    compiled_sqls: list[str] = []

    class _CaptureSession:
        async def execute(self, stmt: Any) -> Any:
            compiled_sqls.append(
                str(stmt.compile(dialect=postgresql.dialect()))
            )

            class _EmptyResult:
                def all(self) -> list[Any]:
                    return []

                def scalars(self) -> Any:
                    return self

                def scalar_one_or_none(self) -> Any:
                    return uuid4()

            return _EmptyResult()

    # 1) 代码检索 FTS 路径
    code_engine = HybridRetrievalEngine(session=_CaptureSession())
    await code_engine._lexical_search(
        RetrievalRequest(query="create order", repository_id=uuid4(), revision_id=uuid4())
    )
    assert any("to_tsvector('simple', code_chunks.text)" in sql for sql in compiled_sqls), compiled_sqls

    # 2) 长期记忆 FTS 路径
    compiled_sqls.clear()
    mem_retriever = MemoryRetriever(session=_CaptureSession())
    await mem_retriever._route_lexical(
        MemoryQuery(text="utc datetime", owner_id=uuid4())
    )
    assert any("to_tsvector('simple', memories.title" in sql for sql in compiled_sqls), compiled_sqls


# ── 3. 数据库连接池健壮性与 Celery 跨事件循环隔离 ───────────────────


def test_database_pool_config_and_null_pool_and_run_async(monkeypatch) -> None:
    """验证 API 池开启 pre_ping/recycle，Worker 支持 NullPool，且 _run_async 每次收尾释放连接。"""
    api_engine = create_db_engine(null_pool=False)
    assert api_engine.sync_engine.pool._pre_ping is True
    assert api_engine.sync_engine.pool._recycle == 1800

    worker_engine = create_db_engine(null_pool=True)
    assert isinstance(worker_engine.sync_engine.pool, NullPool)

    # 验证 Celery _run_async 连续多次运行在不同 Event Loop 下均调用 dispose_engine 清理
    from repoforge_core.shared.infrastructure import database as db_mod
    from repoforge_worker import tasks as worker_tasks

    disposed_loops: list[asyncio.AbstractEventLoop] = []

    async def _fake_dispose() -> None:
        disposed_loops.append(asyncio.get_running_loop())

    monkeypatch.setattr(db_mod, "dispose_engine", _fake_dispose)

    async def _work(x: int) -> int:
        return x * 2

    assert worker_tasks._run_async(_work(3)) == 6
    assert worker_tasks._run_async(_work(5)) == 10
    assert len(disposed_loops) == 2
    assert disposed_loops[0] is not disposed_loops[1]  # 两次独立 Event Loop 均干净执行并释放
    assert disposed_loops[0].is_closed() and disposed_loops[1].is_closed()


# ── 4. RunEventPublisher 并发 seq 严格递增 + IntegrityError 重试 ────


async def test_run_event_publisher_concurrent_seq_and_integrity_retry() -> None:
    """模拟多智能体并行子任务同时 emit，验证无撞键丢事件且遇并发冲突可自动恢复。"""
    from repoforge_worker.events import RunEventPublisher

    stored_seqs: list[int] = []
    fail_once = {"armed": True}

    class _FakeScalarResult:
        def __init__(self, val: int) -> None:
            self._val = val

        def scalar(self) -> int:
            return self._val

    class _FakeSession:
        def __init__(self) -> None:
            self._pending: list[Any] = []

        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def execute(self, _stmt: Any) -> _FakeScalarResult:
            await asyncio.sleep(0.005)  # 制造并发调度切换点，验证锁保护有效
            return _FakeScalarResult(max(stored_seqs, default=0))

        def add(self, obj: Any) -> None:
            self._pending.append(obj)

        async def commit(self) -> None:
            for obj in self._pending:
                # 首次模拟另一进程抢先写入了 seq=1，触发唯一约束冲突
                if fail_once["armed"] and obj.seq == 1:
                    fail_once["armed"] = False
                    stored_seqs.append(1)
                    raise IntegrityError("INSERT", {}, Exception("duplicate key uq_run_event_seq"))
                if obj.seq in stored_seqs:
                    raise IntegrityError("INSERT", {}, Exception("duplicate key"))
                stored_seqs.append(obj.seq)

        async def rollback(self) -> None:
            self._pending.clear()

    publisher = RunEventPublisher(session_factory=lambda: _FakeSession(), run_id=uuid4())  # type: ignore[arg-type]
    # 屏蔽真实 Redis 推送，专注测 DB 落库与 seq 并发保护
    published_seqs: list[int] = []

    async def _fake_publish(seq: int, _event_type: str, _payload: dict[str, Any]) -> None:
        published_seqs.append(seq)

    publisher._publish = _fake_publish  # type: ignore[method-assign]

    # 8 个并行协程同时发送事件
    returned = await asyncio.gather(
        *(publisher.emit_raw("multiagent.subtask_started", {"i": i}) for i in range(8))
    )

    # 因为 seq=1 被外部进程抢占，本进程 8 条事件应自动重试并严格落到 2..9，零丢失零重复
    assert sorted(returned) == list(range(2, 10))
    assert published_seqs == list(range(2, 10))
    assert len(set(stored_seqs)) == 9  # 外部 1 条 + 本进程 8 条


# ── 5. Worker 原子 CAS 抢占与租约释放 ────────────────────────────────


async def test_worker_claim_run_atomic_cas_and_lease_release(monkeypatch) -> None:
    """验证双 Worker 并发抢占同一 QUEUED Run 时只有一个成功，且终态会释放租约并递增 version。"""
    from repoforge_core.runs.orm_models import RunStatus
    from repoforge_worker import runner as worker_runner

    run_id = uuid4()
    db_row: dict[str, Any] = {
        "id": run_id,
        "status": RunStatus.QUEUED,
        "version": 1,
        "lease_owner": None,
        "lease_expires_at": None,
        "error_message": None,
    }

    class _FakeRunObj:
        @property
        def status(self) -> RunStatus:
            return db_row["status"]

        @status.setter
        def status(self, v: RunStatus) -> None:
            db_row["status"] = v

        @property
        def version(self) -> int:
            return db_row["version"]

        @version.setter
        def version(self, v: int) -> None:
            db_row["version"] = v

        @property
        def lease_owner(self) -> str | None:
            return db_row["lease_owner"]

        @lease_owner.setter
        def lease_owner(self, v: str | None) -> None:
            db_row["lease_owner"] = v

        @property
        def lease_expires_at(self) -> Any:
            return db_row["lease_expires_at"]

        @lease_expires_at.setter
        def lease_expires_at(self, v: Any) -> None:
            db_row["lease_expires_at"] = v

        @property
        def error_message(self) -> str | None:
            return db_row["error_message"]

        @error_message.setter
        def error_message(self, v: str | None) -> None:
            db_row["error_message"] = v

    class _FakeCasResult:
        def __init__(self, claimed: Any) -> None:
            self._claimed = claimed

        def scalar_one_or_none(self) -> Any:
            return self._claimed

    class _FakeSession:
        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def execute(self, stmt: Any) -> _FakeCasResult:
            # 模拟数据库级原子 CAS：仅当 status == QUEUED 时成功置为 RUNNING 并写租约
            if db_row["status"] == RunStatus.QUEUED:
                db_row["status"] = RunStatus.RUNNING
                db_row["version"] += 1
                db_row["lease_owner"] = "worker-1"
                db_row["lease_expires_at"] = "future"
                return _FakeCasResult(run_id)
            return _FakeCasResult(None)

        async def get(self, _model: Any, _pk: Any) -> _FakeRunObj:
            return _FakeRunObj()

        async def commit(self) -> None:
            return None

    monkeypatch.setattr(worker_runner, "AsyncSessionLocal", lambda: _FakeSession())

    # Worker 1 抢占成功，Worker 2 原子 CAS 失败
    assert await worker_runner._claim_run(run_id, expected_status=RunStatus.QUEUED, lease_owner="worker-1") is True
    assert await worker_runner._claim_run(run_id, expected_status=RunStatus.QUEUED, lease_owner="worker-2") is False
    assert db_row["version"] == 2
    assert db_row["lease_owner"] == "worker-1"

    # 迁移到终态 SUCCEEDED 后，必须清空租约并再次递增 version
    await worker_runner._transition(run_id, RunStatus.SUCCEEDED)
    assert db_row["status"] == RunStatus.SUCCEEDED
    assert db_row["version"] == 3
    assert db_row["lease_owner"] is None
    assert db_row["lease_expires_at"] is None


# ── 6. Alembic 迁移脚本线性完整性检查 ────────────────────────────────


def test_alembic_revision_chain_integrity() -> None:
    """确认迁移目录中所有脚本首尾相连、单主干无分叉。"""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    root = Path(__file__).resolve().parents[2]
    cfg = Config(str(root / "alembic.ini"))
    script = ScriptDirectory.from_config(cfg)

    heads = script.get_heads()
    assert heads == ["0004_performance_indexes"]
    revs = [r.revision for r in script.walk_revisions()]
    assert revs == [
        "0004_performance_indexes",
        "0003_run_lease",
        "0002_indexes",
        "0001_initial",
    ]
