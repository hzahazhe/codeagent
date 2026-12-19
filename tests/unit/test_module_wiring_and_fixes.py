"""
全模块主链路接线与边界 Bug 修复回归测试 ──────────────────────────

覆盖 5 项核心能力：
1. `runs/lease.py` 接入 Worker：`recover_expired_leases()` 自动回收过期僵死 RUNNING Run 并写审计事件；
2. `agents/loop.py` 接入 `AgentHarness`：按 `profile.strategy` 解析策略并透出 `strategy` 与 `loop_phase`；
3. `approvals` 有效期拦截：超时审批单自动落为 `EXPIRED` 并返回 HTTP 409；
4. `cancel_run` 非运行态立即取消：`WAITING_APPROVAL` 取消时直接迁为 `CANCELLED` 并作废待审单，绝不卡死；
5. `graphs/definitions.py` 静态图蓝图通过 `/api/v1/agents/graphs` 对外暴露。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException

from repoforge_core.agents.harness import AgentHarness, AgentRequest
from repoforge_core.agents.model_provider import FakeChatModel, ModelResponse
from repoforge_core.agents.profiles import AgentProfile
from repoforge_core.runs.orm_models import ApprovalStatus, RunStatus


# ── 1. 僵死 Run 租约过期自动回收（接入 runs/lease.py） ───────────────


async def test_recover_expired_leases_marks_stale_runs_failed(monkeypatch) -> None:
    """过期租约的 RUNNING 任务必须被自动标记 FAILED、释放租约、递增 version 并发射审计事件。"""
    from repoforge_core.shared.infrastructure import database as db_mod
    from repoforge_worker import events as worker_events
    from repoforge_worker.relay import recover_expired_leases

    stale_id = uuid4()

    class _FakeRun:
        id = stale_id
        status = RunStatus.RUNNING
        lease_owner: str | None = "crashed-host:999"
        lease_expires_at: datetime | None = datetime.now(UTC) - timedelta(minutes=10)
        version = 3
        error_message: str | None = None

    fake_run = _FakeRun()

    class _FakeResult:
        def scalars(self) -> _FakeResult:
            return self

        def all(self) -> list[_FakeRun]:
            return [fake_run]

    class _FakeSession:
        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def execute(self, _stmt: Any) -> _FakeResult:
            return _FakeResult()

        async def commit(self) -> None:
            return None

    emitted: list[tuple[str, dict[str, Any]]] = []

    class _FakePublisher:
        def __init__(self, _sf: Any, _rid: Any) -> None:
            pass

        async def emit_raw(self, event_type: str, payload: dict[str, Any]) -> int:
            emitted.append((event_type, payload))
            return 1

        async def close(self) -> None:
            return None

    monkeypatch.setattr(db_mod, "AsyncSessionLocal", lambda: _FakeSession())
    monkeypatch.setattr(worker_events, "RunEventPublisher", _FakePublisher)

    summary = await recover_expired_leases()
    assert summary["recovered"] == 1
    assert summary["run_ids"] == [str(stale_id)]
    assert fake_run.status == RunStatus.FAILED
    assert fake_run.lease_owner is None
    assert fake_run.lease_expires_at is None
    assert fake_run.version == 4
    assert emitted and emitted[0][0] == "run.lease_expired"


# ── 2. AgentHarness 接入 LoopStrategyRegistry ────────────────────────


async def test_harness_resolves_loop_strategy_and_emits_phase() -> None:
    """验证 Harness 按 profile.strategy 解析策略、未知策略安全回退 react，并在事件与结果中透出。"""
    harness = AgentHarness(FakeChatModel(responses=[ModelResponse(content="审查通过")]))
    req = AgentRequest(run_id=uuid4(), node_execution_id=uuid4(), objective="审查代码")
    review_profile = AgentProfile(
        key="review_agent", purpose="审查代码", strategy="reflect_verify", max_iterations=4
    )

    async def _noop_exec(_name: str, _args: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}

    res = await harness.execute(req, review_profile, _noop_exec)
    assert res.success is True
    assert res.output["strategy"] == "reflect_verify"
    iter_events = [e for e in res.events if e["event_type"] == "agent.iteration"]
    assert iter_events and iter_events[0]["payload"]["strategy"] == "reflect_verify"
    assert iter_events[0]["payload"]["loop_phase"] == "stop_continue"

    # 未知策略名应安全回退默认 "react" 而不崩溃
    harness2 = AgentHarness(FakeChatModel(responses=[ModelResponse(content="ok")]))
    weird_profile = AgentProfile(key="custom", purpose="测试", strategy="nonexistent_strategy")
    res2 = await harness2.execute(req, weird_profile, _noop_exec)
    assert res2.success is True
    assert res2.output["strategy"] == "react"


# ── 3. 审批单过期自动拒绝并落为 EXPIRED ──────────────────────────────


async def test_decide_approval_rejects_expired_approval() -> None:
    """超时的 PENDING 审批单不可再被批准，应自动标记 EXPIRED 并返回 HTTP 409。"""
    from repoforge_api.routes.approvals import ApprovalDecisionRequest, decide_approval

    class _FakeApproval:
        id = uuid4()
        run_id = uuid4()
        status = ApprovalStatus.PENDING
        expires_at = datetime.now(UTC) - timedelta(minutes=5)
        decided_by: str | None = None
        decision_reason: str | None = None
        decided_at: datetime | None = None

    fake_approval = _FakeApproval()
    committed = {"count": 0}

    class _FakeSession:
        async def get(self, _model: Any, _pk: Any) -> _FakeApproval:
            return fake_approval

        async def commit(self) -> None:
            committed["count"] += 1

    with pytest.raises(HTTPException) as exc_info:
        await decide_approval(
            fake_approval.id,
            ApprovalDecisionRequest(decision="approve", reason="ok"),
            _FakeSession(),  # type: ignore[arg-type]
        )

    assert exc_info.value.status_code == 409
    assert fake_approval.status == ApprovalStatus.EXPIRED
    assert committed["count"] == 1


# ── 4. WAITING_APPROVAL 取消时立即迁为 CANCELLED 并作废待审单 ────────


async def test_cancel_run_immediately_cancels_waiting_approval() -> None:
    """等待审批态的 Run 无活跃 Worker，取消接口必须直接将其置为 CANCELLED 并过期关联审批单。"""
    from repoforge_api.routes.runs import cancel_run

    class _FakeRun:
        id = uuid4()
        status = RunStatus.WAITING_APPROVAL
        version = 2
        lease_owner: str | None = None
        lease_expires_at: datetime | None = None
        cancel_requested_at: datetime | None = None

    class _FakePendingApproval:
        status = ApprovalStatus.PENDING

    fake_run = _FakeRun()
    fake_approval = _FakePendingApproval()

    class _FakeResult:
        def scalars(self) -> _FakeResult:
            return self

        def all(self) -> list[_FakePendingApproval]:
            return [fake_approval]

    class _FakeSession:
        async def get(self, _model: Any, _pk: Any) -> _FakeRun:
            return fake_run

        async def execute(self, _stmt: Any) -> _FakeResult:
            return _FakeResult()

        async def commit(self) -> None:
            return None

    resp = await cancel_run(fake_run.id, _FakeSession())  # type: ignore[arg-type]
    assert resp["status"] == "cancelled"
    assert fake_run.status == RunStatus.CANCELLED
    assert fake_run.version == 3
    assert fake_run.cancel_requested_at is not None
    assert fake_approval.status == ApprovalStatus.EXPIRED


# ── 5. 静态图蓝图 API 暴露（接入 graphs/definitions.py） ─────────────


async def test_graph_definitions_api_exposes_static_blueprints() -> None:
    """验证 /api/v1/agents/graphs 直接暴露 definitions.py 的双图蓝图与最新 13 节点拓扑。"""
    from repoforge_api.routes.agents import get_graph_definition, list_graph_definitions

    graphs = await list_graph_definitions()
    names = {g["name"] for g in graphs}
    assert {"software_change_v1", "code_question_v1"} <= names

    sc = await get_graph_definition("software_change_v1")
    node_keys = {n["key"] for n in sc["nodes"]}
    assert "complexity_router" in node_keys
    assert "fast_plan" in node_keys
    assert "approval_gate" in node_keys

    with pytest.raises(HTTPException) as exc_info:
        await get_graph_definition("unknown_graph")
    assert exc_info.value.status_code == 404
