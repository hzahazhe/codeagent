"""
后端全模块体检修复专项回归测试 ─────────────────────────────────

验证 5 项生产级缺陷修复与 `documents.split_markdown` 接入：
1. ResultVerifier：触碰 `.env` / `..` 路径逃逸直接判 `Verdict.FAIL`（policy 红线），绝不退回 REPAIR；
2. SQLAlchemy AsyncSession 并发安全：`HybridRetrievalEngine` 与 `MemoryRetriever` 不在同一 session 上并发 `execute()`；
3. HybridRetrievalEngine：`file_patterns` 与 `symbol_kinds` 过滤真实生效；
4. FastAPI 路由修复：`MemoryFeedbackRequest` 正确使用 Pydantic `Field`、`MemoryResponse.tags` 无共享可变默认值、`POST /approvals/search` 非法状态返回 400；
5. RepositoryIndexer：拦截 `credentials.json` / `secrets.yaml` 不入索引，且 `.md` 文件经 `documents.split_markdown` 产出带父标题上下文的 `markdown_section` 分块。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from repoforge_api.routes.approvals import ApprovalSearchRequest, search_approvals
from repoforge_api.routes.memories import MemoryFeedbackRequest, MemoryResponse
from repoforge_core.agents.verifier import ResultVerifier, Verdict
from repoforge_core.indexing.indexer import RepositoryIndexer
from repoforge_core.memory.models import MemoryQuery
from repoforge_core.memory.retrieval import MemoryRetriever
from repoforge_core.repositories.domain.models import CodeChunk, Repository, RepositoryStatus
from repoforge_core.retrieval.engine import (
    HybridRetrievalEngine,
    RecallSource,
    RetrievalHit,
    RetrievalRequest,
)


class _StrictSerialAsyncSession:
    """
    模拟真实 PostgreSQL + SQLAlchemy AsyncSession 的单连接约束：
    只要同时有 2 个协程并发进入 `execute()`，立刻抛出 AssertionError 暴露并发冲突。
    """

    def __init__(self) -> None:
        self._in_flight = 0
        self.calls = 0

    async def execute(self, _stmt: object) -> object:
        self._in_flight += 1
        self.calls += 1
        try:
            assert self._in_flight == 1, "禁止在同一 AsyncSession 上并发调用 execute()！"
            await asyncio.sleep(0.005)  # 主动让出事件循环：若外部用了 asyncio.gather 并发查库，此处必炸
            return SimpleNamespace(
                all=lambda: [],
                scalars=lambda: SimpleNamespace(all=lambda: []),
                scalar_one_or_none=lambda: None,
            )
        finally:
            self._in_flight -= 1

    async def commit(self) -> None:
        return None


class _FakeIndexSession:
    """轻量内存数据库会话替身：收集 RepositoryIndexer 写入的全部 ORM 对象供断言。"""

    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None


# ── 1. ResultVerifier 安全红线必须判 FAIL ────────────────────────


async def test_verifier_fails_immediately_on_forbidden_or_traversal_path() -> None:
    verifier = ResultVerifier()
    res = await verifier.verify(
        acceptance_criteria={},
        evidence={"test_exit_code": 0, "modified_files": ["../outside.py"]},
    )
    assert res.verdict == Verdict.FAIL


# ── 2. AsyncSession 单会话严禁并发 execute() ─────────────────────


async def test_hybrid_retrieval_never_runs_concurrent_db_queries_on_same_session() -> None:
    session = _StrictSerialAsyncSession()
    engine = HybridRetrievalEngine(session=session, latest_revision_only=False)
    hits = await engine.search(RetrievalRequest(query="create_order", repository_id=uuid4()))
    assert hits == []
    assert session.calls >= 2  # 确认确实调用了多路 DB 查询且全部严格串行


async def test_memory_retriever_never_runs_concurrent_db_queries_on_same_session() -> None:
    session = _StrictSerialAsyncSession()
    retriever = MemoryRetriever(session=session)
    res = await retriever.search(MemoryQuery(owner_id=uuid4(), text="order bug"))
    assert res.memories == []
    assert session.calls >= 3  # exact + lexical + recent 三路均安全串行完成


# ── 3. file_patterns 与 symbol_kinds 过滤生效 ────────────────────


def test_retrieval_filter_hits_respects_file_patterns_and_symbol_kinds() -> None:
    hits = [
        RetrievalHit(
            text="a",
            file_path="app/services/order.py",
            start_line=1,
            end_line=10,
            source=RecallSource.SYMBOL,
            score=1.0,
            symbol_kind="function",
        ),
        RetrievalHit(
            text="b",
            file_path="app/models/order.py",
            start_line=1,
            end_line=10,
            source=RecallSource.SYMBOL,
            score=0.9,
            symbol_kind="class",
        ),
        RetrievalHit(
            text="c",
            file_path="docs/README.md",
            start_line=1,
            end_line=10,
            source=RecallSource.LEXICAL,
            score=0.8,
            symbol_kind=None,
        ),
    ]
    py_only = HybridRetrievalEngine._filter_hits(hits, ["*.py"], [])
    assert [h.file_path for h in py_only] == ["app/services/order.py", "app/models/order.py"]

    svc_fn_only = HybridRetrievalEngine._filter_hits(hits, ["app/services/*"], ["function"])
    assert [h.file_path for h in svc_fn_only] == ["app/services/order.py"]


# ── 4. FastAPI DTO 与审批状态错误码修复 ──────────────────────────


def test_memory_dtos_use_pydantic_field_and_no_shared_mutable_tags() -> None:
    req = MemoryFeedbackRequest(feedback="positive")
    assert req.feedback == "positive"

    m1 = MemoryResponse(
        id=uuid4(),
        scope_type="repository",
        memory_type="episodic",
        title="t1",
        content="c1",
        confidence=0.9,
        importance=0.8,
        evidence_count=1,
    )
    m2 = MemoryResponse(
        id=uuid4(),
        scope_type="repository",
        memory_type="episodic",
        title="t2",
        content="c2",
        confidence=0.9,
        importance=0.8,
        evidence_count=1,
    )
    m1.tags.append("bugfix")
    assert m2.tags == []


async def test_approvals_search_returns_400_on_invalid_status() -> None:
    session = _StrictSerialAsyncSession()
    with pytest.raises(HTTPException) as exc_info:
        await search_approvals(ApprovalSearchRequest(status="not_a_real_status"), session)  # type: ignore[arg-type]
    assert exc_info.value.status_code == 400


# ── 5. RepositoryIndexer 敏感文件过滤 + Markdown 标题切分 ────────


async def test_indexer_skips_sensitive_files_and_uses_markdown_section_chunking(
    tmp_path: Path,
) -> None:
    (tmp_path / "credentials.json").write_text('{"api_key": "sk-secret"}', encoding="utf-8")
    (tmp_path / "secrets.yaml").write_text("db_password: supersecret\n", encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "# RepoForge 架构\n\n总览说明。\n\n### 检索流水线\n\n四路召回与精排说明。\n",
        encoding="utf-8",
    )

    repo = Repository(
        id=uuid4(),
        name="demo",
        source_path=str(tmp_path),
        status=RepositoryStatus.REGISTERED,
    )
    session = _FakeIndexSession()
    stats = await RepositoryIndexer(session=session, embedding_model=None).index(repo)

    assert stats.skipped_sensitive == 2
    assert stats.files == 1  # 只索引了 README.md

    md_chunks = [obj for obj in session.added if isinstance(obj, CodeChunk)]
    assert len(md_chunks) >= 2
    assert all(c.chunk_type == "markdown_section" for c in md_chunks)
    assert any("RepoForge 架构" in c.text and "检索流水线" in c.text for c in md_chunks)
    assert not any("sk-secret" in c.text or "supersecret" in c.text for c in md_chunks)


# ── 6. apply_patch 双层安全防线（PolicyEngine + WorkspaceToolExecutor）──


async def test_apply_patch_blocked_on_sensitive_or_escape_targets(tmp_path: Path) -> None:
    """验证 unified diff 补丁试图修改 .env / .git/hooks / 路径逃逸时在策略层和执行层均被拦死。"""
    from repoforge_core.tools.builtin import create_executor
    from repoforge_core.tools.policy import RiskLevel, sandboxed_after_approval

    evil_env_patch = (
        "diff --git a/.env b/.env\n"
        "--- a/.env\n"
        "+++ b/.env\n"
        "@@ -1 +1 @@\n"
        "-A=1\n"
        "+A=2\n"
    )
    evil_hook_patch = (
        "diff --git a/.git/hooks/pre-commit b/.git/hooks/pre-commit\n"
        "--- /dev/null\n"
        "+++ b/.git/hooks/pre-commit\n"
        "@@ -0,0 +1 @@\n"
        "+#!/bin/sh\n"
    )
    evil_escape_patch = (
        "--- a/../../outside.py\n"
        "+++ b/../../outside.py\n"
        "@@ -1 +1 @@\n"
        "-x\n"
        "+y\n"
    )

    policy = sandboxed_after_approval()
    for p in (evil_env_patch, evil_hook_patch, evil_escape_patch):
        assert policy.evaluate("workspace.apply_patch", RiskLevel.WRITE, {"patch": p}).denied

    executor = create_executor(tmp_path, read_only=False)
    for p in (evil_env_patch, evil_hook_patch, evil_escape_patch):
        res = await executor("workspace.apply_patch", {"patch": p})
        assert res["ok"] is False


# ── 7. _symbol_search 消除 N+1 且每个符号保留自身 symbol_kind ─────────


async def test_symbol_search_batches_chunks_and_preserves_each_symbol_kind() -> None:
    """验证命中 2 个不同类型的符号时，仅发 1 次批量 IN 查询，且各自代码块保留正确的 symbol_kind。"""
    sym1_id, sym2_id = uuid4(), uuid4()
    fake_symbols = [
        SimpleNamespace(
            id=sym1_id,
            name="OrderService",
            kind="class",
            file_path="app/order.py",
            span='{"start_line": 1, "end_line": 20}',
            signature="class OrderService",
            docstring="order class",
        ),
        SimpleNamespace(
            id=sym2_id,
            name="create_order",
            kind="function",
            file_path="app/order.py",
            span='{"start_line": 25, "end_line": 40}',
            signature="def create_order()",
            docstring="create fn",
        ),
    ]
    fake_chunks = [
        SimpleNamespace(
            id=uuid4(),
            symbol_id=sym1_id,
            file_path="app/order.py",
            start_line=1,
            end_line=20,
            text="class OrderService: pass",
        ),
        SimpleNamespace(
            id=uuid4(),
            symbol_id=sym2_id,
            file_path="app/order.py",
            start_line=25,
            end_line=40,
            text="def create_order(): pass",
        ),
    ]

    class _CountingSymbolSession:
        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, _stmt: object) -> object:
            self.calls += 1
            rows = fake_symbols if self.calls == 1 else fake_chunks
            return SimpleNamespace(scalars=lambda r=rows: SimpleNamespace(all=lambda: r))

    session = _CountingSymbolSession()
    engine = HybridRetrievalEngine(session=session, latest_revision_only=False)
    hits = await engine._symbol_search(RetrievalRequest(query="order", repository_id=uuid4()))

    assert session.calls == 2  # 1 次查 symbols + 1 次批量 IN 查 chunks（消除 N+1）
    fn_chunks = [h for h in hits if h.symbol_name == "create_order" and h.chunk_id is not None]
    assert len(fn_chunks) == 1
    assert fn_chunks[0].symbol_kind == "function"  # 修复前会被错贴成第 1 个符号的 "class"


# ── 8. LangGraph review_agent 兼容纯新建文件 & result_verifier 红线闭环 ──


async def test_review_agent_handles_untracked_new_file_and_verifier_receives_modified_files(
    tmp_path: Path,
) -> None:
    """
    1) 纯新建文件（diff 为空但 files_modified 非空）不应被 review_agent 误判为空变更；
    2) 新建文件若含硬编码密钥仍须被 review_agent 拦截；
    3) result_verifier 节点必须把真实 files_modified 传给 ResultVerifier，改了 .env 直接判 fail。
    """
    from repoforge_core.agents.model_provider import FakeChatModel, ModelResponse
    from repoforge_core.graphs.langgraph_impl import GraphServices, _make_software_change_nodes
    from repoforge_core.tools.builtin import create_executor

    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "coupon.py").write_text("def apply_coupon(x):\n    return x\n", encoding="utf-8")

    async def _noop_emit(_evt: object) -> None:
        return None

    services = GraphServices(
        model=FakeChatModel(responses=[ModelResponse(content='{"approved": true, "concerns": []}')]),
        tool_executor=create_executor(tmp_path, read_only=True),
        emit=_noop_emit,
        repo_root=str(tmp_path),
    )
    nodes = _make_software_change_nodes(services)

    # 1) 纯新建干净文件：review_agent 应批准，不再因 git diff 为空误杀
    clean_review = await nodes["review_agent"](
        {
            "run_id": str(uuid4()),
            "implementation_plan": {"changes": [{"path": "app/coupon.py", "action": "create"}]},
            "code_changes": {"diff": "", "files_modified": ["app/coupon.py"]},
        }
    )
    assert clean_review["review_result"]["approved"] is True

    # 2) 新建文件里混入 API Key：review_agent 必须拦截
    (tmp_path / "app" / "coupon.py").write_text('KEY = "sk-live-secret-token"\n', encoding="utf-8")
    services.model = FakeChatModel(responses=[ModelResponse(content='{"approved": true, "concerns": []}')])
    secret_review = await nodes["review_agent"](
        {
            "run_id": str(uuid4()),
            "implementation_plan": {"changes": [{"path": "app/coupon.py", "action": "create"}]},
            "code_changes": {"diff": "", "files_modified": ["app/coupon.py"]},
        }
    )
    assert secret_review["review_result"]["approved"] is False
    assert any("密钥" in c for c in secret_review["review_result"]["concerns"])

    # 3) result_verifier 收到修改 .env 的真实 files_modified 时，必须判 fail 且 verification_passed=False
    ver = await nodes["result_verifier"](
        {
            "objective": "demo",
            "code_changes": {"diff": "diff --git ...", "files_modified": [".env", "app/coupon.py"]},
            "test_result": {"passed": True},
            "review_result": {"approved": True},
            "implementation_plan": {},
        }
    )
    assert ver["verification_passed"] is False
    assert ver["verification_report"]["verdict"] == "fail"
