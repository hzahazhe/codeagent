"""
多智能体协作系统（Coordinator）测试 ─────────────────────────────

覆盖设计文档 §14：
- 角色定义与默认注册表（§14.3 / §14.4）
- 任务/消息/Artifact 数据模型（§14.5 / §14.8 / §14.9）
- Coordinator 拆分与编译：无环校验、角色合法、写权限、预算（§14.6）
- 权限继承交集（§14.13）
- 预算层级 Reservation（§14.12）
- 完成汇总（§14.15）
"""

from __future__ import annotations

from uuid import UUID

import pytest
from repoforge_core.multiagent.coordinator import Coordinator, DecompositionPlan, SubTaskSpec
from repoforge_core.multiagent.permissions import (
    BudgetLedger,
    PermissionScope,
    resolve_effective_permissions,
)
from repoforge_core.multiagent.profiles import (
    CODING_AGENT,
    COORDINATOR_AGENT,
    default_role_specs,
)
from repoforge_core.multiagent.tasks import (
    AgentTask,
    MessageType,
    allowed_types_for,
)
from repoforge_core.shared.domain.errors import ValidationError


def _coordinator() -> Coordinator:
    return Coordinator(role_specs=default_role_specs())


def _plan(tasks: list[SubTaskSpec]) -> DecompositionPlan:
    return DecompositionPlan(goal="重构认证模块", tasks=tuple(tasks))


def _research(client_id: str = "research-auth") -> SubTaskSpec:
    return SubTaskSpec(
        client_id=client_id,
        role="research",
        objective="分析认证流程",
        output_schema="ResearchReport",
        token_budget=1000,
    )


def _coding(
    client_id: str = "implement-auth", deps: tuple[str, ...] = ("research-auth",)
) -> SubTaskSpec:
    return SubTaskSpec(
        client_id=client_id,
        role="coding",
        objective="实现重构",
        dependencies=deps,
        output_schema="CodeChangeReport",
        token_budget=2000,
    )


def _review(
    client_id: str = "review-auth", deps: tuple[str, ...] = ("implement-auth",)
) -> SubTaskSpec:
    return SubTaskSpec(
        client_id=client_id,
        role="review",
        objective="审查改动",
        dependencies=deps,
        output_schema="ReviewReport",
        token_budget=500,
    )


# ═════════════════════════════════════════════════════════════════
# 角色定义
# ═════════════════════════════════════════════════════════════════


def test_default_roles_include_core_four() -> None:
    specs = default_role_specs()
    assert {"coordinator", "research", "coding", "review"} <= set(specs.keys())


def test_coordinator_does_not_write_files() -> None:
    assert COORDINATOR_AGENT.writes_files is False


def test_coding_can_delegate_to_test() -> None:
    assert "test" in CODING_AGENT.allowed_delegates


# ═════════════════════════════════════════════════════════════════
# 数据模型
# ═════════════════════════════════════════════════════════════════


def test_task_ready_when_deps_completed() -> None:
    task = AgentTask(
        id=UUID(int=0),
        client_id="x",
        role="coding",
        title="x",
        objective="o",
        dependencies=("a", "b"),
    )
    assert task.is_ready({"a", "b"}) is True
    assert task.is_ready({"a"}) is False


def test_message_white_list_rejects_scheduling_from_non_coordinator() -> None:
    # review 角色不能接收 TASK_ASSIGNED（只有 coordinator 能调度）
    assert MessageType.TASK_ASSIGNED not in allowed_types_for("review")
    assert MessageType.TASK_ASSIGNED in allowed_types_for("coordinator")


# ═════════════════════════════════════════════════════════════════
# Coordinator 拆分与编译
# ═════════════════════════════════════════════════════════════════


def test_valid_plan_compiles() -> None:
    c = _coordinator()
    plan = _plan([_research(), _coding(), _review()])
    frag = c.validate_and_compile(
        plan,
        root_budget=5000,
        parent_permissions=PermissionScope(tools=frozenset(), write_allowed=True),
    )
    assert len(frag.tasks) == 3
    assert frag.content_hash
    assert frag.budget_ledger is not None
    assert frag.budget_ledger.total_reserved() == 3500


def test_cycle_detection() -> None:
    c = _coordinator()
    b = SubTaskSpec("b", "coding", "x", dependencies=("a",), output_schema="X", token_budget=100)
    a_cyclic = SubTaskSpec(
        "a", "research", "x", dependencies=("b",), output_schema="X", token_budget=100
    )
    plan = _plan([a_cyclic, b])
    with pytest.raises(ValidationError, match="循环依赖"):
        c.validate_and_compile(plan, root_budget=1000, parent_permissions=PermissionScope())


def test_unknown_role_rejected() -> None:
    c = _coordinator()
    bad = SubTaskSpec("x", "hacker", "o", output_schema="X", token_budget=10)
    with pytest.raises(ValidationError, match="未知角色"):
        c.validate_and_compile(_plan([bad]), root_budget=1000, parent_permissions=PermissionScope())


def test_write_permission_not_escalated() -> None:
    c = _coordinator()
    # 父级不允许写，但 coding 需要写 → 必须拒绝
    with pytest.raises(ValidationError, match="写权限"):
        c.validate_and_compile(
            _plan([_coding(deps=())]),
            root_budget=5000,
            parent_permissions=PermissionScope(tools=frozenset(), write_allowed=False),
        )


def test_budget_overflow_rejected() -> None:
    c = _coordinator()
    # 三个任务预算 3500，根预算只有 3000 → 拒绝
    with pytest.raises(ValidationError, match="预算不足"):
        c.validate_and_compile(
            _plan([_research(), _coding(), _review()]),
            root_budget=3000,
            parent_permissions=PermissionScope(write_allowed=True),
        )


def test_duplicate_client_id_rejected() -> None:
    c = _coordinator()
    a1 = _research("dup")
    a2 = _research("dup")
    with pytest.raises(ValidationError, match="重复"):
        c.validate_and_compile(
            _plan([a1, a2]), root_budget=5000, parent_permissions=PermissionScope()
        )


def test_missing_dependency_rejected() -> None:
    c = _coordinator()
    bad = SubTaskSpec(
        "x", "coding", "o", dependencies=("ghost",), output_schema="X", token_budget=10
    )
    with pytest.raises(ValidationError, match="不存在"):
        c.validate_and_compile(_plan([bad]), root_budget=1000, parent_permissions=PermissionScope())


# ═════════════════════════════════════════════════════════════════
# 权限继承（交集）
# ═════════════════════════════════════════════════════════════════


def test_effective_permissions_is_intersection() -> None:
    layers = {
        "user": PermissionScope(tools=frozenset({"a", "b", "c"}), write_allowed=True),
        "profile": PermissionScope(tools=frozenset({"b", "c"}), write_allowed=True),
        "task": PermissionScope(tools=frozenset({"c"}), write_allowed=False),
    }
    eff = resolve_effective_permissions(layers)
    assert eff.result.tools == frozenset({"c"})
    assert eff.allows_write() is False
    assert eff.allows_tool("c") is True
    assert eff.allows_tool("a") is False


def test_empty_layers_yields_empty_scope() -> None:
    eff = resolve_effective_permissions({})
    assert eff.result.tools == frozenset()
    assert eff.allows_write() is False


# ═════════════════════════════════════════════════════════════════
# 预算层级（Reservation）
# ═════════════════════════════════════════════════════════════════


def test_reservation_reduces_available() -> None:
    ledger = BudgetLedger(root_total=1000, synthesis_reserve=100)
    res = ledger.reserve("t1", 500)
    assert res is not None
    assert ledger.available() == 400  # 1000 - 100 - 500
    assert ledger.total_reserved() == 500


def test_reservation_rejected_when_insufficient() -> None:
    ledger = BudgetLedger(root_total=1000, synthesis_reserve=900)
    assert ledger.reserve("t1", 200) is None  # 只剩 100 可分配


def test_reservation_consume_caps_at_remaining() -> None:
    ledger = BudgetLedger(root_total=1000)
    res = ledger.reserve("t1", 100)
    assert res is not None
    assert res.consume(30) == 30
    assert res.consume(999) == 70  # 只剩 70，只消耗 70
    assert res.exhausted() is True


# ═════════════════════════════════════════════════════════════════
# 完成汇总
# ═════════════════════════════════════════════════════════════════


def test_summarize_distinguishes_completed_and_uncompleted() -> None:
    c = _coordinator()
    frag = c.validate_and_compile(
        _plan([_research(), _coding()]),
        root_budget=5000,
        parent_permissions=PermissionScope(write_allowed=True),
    )
    results = {
        "research-auth": {"ok": True},
        "implement-auth": {"ok": False},
    }
    summary = c.summarize(frag.tasks, results)
    assert summary.completed == ["research-auth"]
    assert summary.uncompleted == ["implement-auth"]


def test_summarize_requires_reviewer_acceptance() -> None:
    c = _coordinator()
    frag = c.validate_and_compile(
        _plan([_review(deps=())]),
        root_budget=5000,
        parent_permissions=PermissionScope(write_allowed=True),
    )
    results = {"review-auth": {"ok": True}}
    # review 未接受 → 进入未解决
    summary = c.summarize(frag.tasks, results, reviewer_accepted={"review-auth": False})
    assert summary.unresolved_questions == ["review 未接受：review-auth"]
