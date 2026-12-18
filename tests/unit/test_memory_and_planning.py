"""
记忆系统分层升级 + 计划系统治理专项测试 ──────────────────────────

覆盖：
1. L2 声明式分层规则（REPOFORGE.md / AGENTS.md / CLAUDE.md + .repoforge/rules/*.md 路径触发）
2. L4 记忆半衰期时间衰减 + 置信度综合打分
3. L4 记忆 SUPERSEDED 版本演化链（高置信度演化替代、低置信度保护拦截）
4. 结构化经验沉淀（根因 + 修改文件 + Repair 教训）
5. 真·确定性计划校验器（拦不存在的 modify 文件、拦 .env / ../ 越权路径）
6. Plan Scope Drift 越界修改守卫
7. 有限次动态重规划（Re-plan）路由决策
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from repoforge_core.graphs.langgraph_impl import (
    _build_structured_experience,
    check_plan_scope_drift,
    route_after_test,
    should_trigger_replan,
    validate_plan_deterministic,
)
from repoforge_core.memory.models import CandidateStatus, Memory, MemoryStatus, MemoryType
from repoforge_core.memory.retrieval import (
    MemoryPromoter,
    compute_memory_decay_factor,
    score_memory,
)
from repoforge_core.memory.rules import load_declarative_rules

# ── 1. L2 声明式分层规则加载 ─────────────────────────────────────


def test_load_declarative_rules_priority_and_glob_scoping(tmp_path: Path) -> None:
    (tmp_path / "REPOFORGE.md").write_text("全局规则：统一使用 pytest。", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("补充规范：保持向后兼容。", encoding="utf-8")

    rules_dir = tmp_path / ".repoforge" / "rules"
    rules_dir.mkdir(parents=True)
    (rules_dir / "orders.md").write_text(
        "---\n"
        "description: 订单模块规则\n"
        'globs: ["app/services/order*.py"]\n'
        "---\n"
        "负数金额必须返回 error 字段。",
        encoding="utf-8",
    )
    (rules_dir / "frontend.md").write_text(
        '---\nglobs: ["apps/web/**/*.tsx"]\n---\n组件必须使用函数式写法。',
        encoding="utf-8",
    )

    res = load_declarative_rules(tmp_path, active_paths=["app/services/order.py"])
    paths = [r.source_path for r in res.rules]
    assert paths == ["REPOFORGE.md", "AGENTS.md", ".repoforge/rules/orders.md"]
    assert ".repoforge/rules/frontend.md" in res.skipped_unmatched

    prompt = res.to_prompt_block()
    assert "仓库硬性规范" in prompt
    assert "统一使用 pytest" in prompt
    assert "负数金额必须返回 error 字段" in prompt
    assert "函数式写法" not in prompt


# ── 2. L4 记忆半衰期时间衰减与综合评分 ───────────────────────────


def test_memory_decay_and_type_specific_scoring() -> None:
    now = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
    assert compute_memory_decay_factor(now, half_life_days=90.0, now=now) == 1.0
    assert (
        abs(
            compute_memory_decay_factor(now - timedelta(days=90), half_life_days=90.0, now=now)
            - 0.5
        )
        < 1e-6
    )
    # 极陈旧记忆触发 min_factor 保底（不彻底归零）
    assert (
        compute_memory_decay_factor(now - timedelta(days=3650), half_life_days=90.0, now=now)
        == 0.25
    )

    fresh_ep = Memory(
        memory_type=MemoryType.EPISODIC,
        confidence=0.9,
        created_at=now - timedelta(days=2),
        updated_at=now - timedelta(days=2),
    )
    old_ep = Memory(
        memory_type=MemoryType.EPISODIC,
        confidence=0.9,
        created_at=now - timedelta(days=180),
        updated_at=now - timedelta(days=180),
    )
    old_sem = Memory(
        memory_type=MemoryType.SEMANTIC,
        confidence=0.9,
        created_at=now - timedelta(days=180),
        updated_at=now - timedelta(days=180),
    )
    # 同等 RRF：近期 > 陈旧；同龄 Semantic（365d）> Episodic（90d）
    assert score_memory(0.05, fresh_ep, now=now) > score_memory(0.05, old_ep, now=now)
    assert score_memory(0.05, old_sem, now=now) > score_memory(0.05, old_ep, now=now)


# ── 3. L4 记忆 SUPERSEDED 版本演化链 ─────────────────────────────


class _FakeResult:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value


class _FakeSessionForPromotion:
    """模拟 MemoryPromoter 的异步数据库会话，验证 8 步校验与 SUPERSEDED 演化链。"""

    def __init__(self, candidate: Any, existing_same_title: Any) -> None:
        self.candidate = candidate
        self.existing_same_title = existing_same_title
        self.added: list[Any] = []
        self._exec_calls = 0

    async def get(self, model: Any, pk: UUID) -> Any:
        return self.candidate if pk == self.candidate.id else None

    async def execute(self, stmt: Any) -> _FakeResult:
        self._exec_calls += 1
        # 第 1 次查 content_hash 去重 -> None
        # 第 2 次查 normalized_key 去重 -> None
        # 第 3 次查同作用域同名记忆 -> existing_same_title
        if self._exec_calls == 3:
            return _FakeResult(self.existing_same_title)
        return _FakeResult(None)

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()
        self.added.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None


async def test_memory_promoter_supersedes_old_version_when_higher_confidence() -> None:
    from repoforge_core.memory.orm_models import Memory as MemoryORM
    from repoforge_core.memory.orm_models import MemoryCandidate as CandidateORM

    scope_id = uuid4()
    old_mem = MemoryORM(
        id=uuid4(),
        owner_id=uuid4(),
        scope_type="repository",
        scope_id=scope_id,
        memory_type=MemoryType.SEMANTIC,
        status=MemoryStatus.ACTIVE,
        title="订单校验约定",
        content="旧约定：允许金额为 0",
        confidence=0.80,
    )
    cand = CandidateORM(
        id=uuid4(),
        run_id=uuid4(),
        owner_id=old_mem.owner_id,
        scope_type="repository",
        scope_id=scope_id,
        proposed_type=MemoryType.SEMANTIC,
        title="订单校验约定",
        content="新约定：负数金额必须返回 error 字段并拒绝创建订单",
        confidence=0.92,
        status=CandidateStatus.PROPOSED,
    )
    session = _FakeSessionForPromotion(cand, old_mem)
    res = await MemoryPromoter(session=session).validate_and_promote(cand.id)

    assert res.success is True
    assert res.status == CandidateStatus.PROMOTED
    assert res.superseded_memory_id == old_mem.id
    assert old_mem.status == MemoryStatus.SUPERSEDED
    assert len(session.added) == 1
    assert session.added[0].supersedes_id == old_mem.id


async def test_memory_promoter_rejects_lower_confidence_overwrite() -> None:
    from repoforge_core.memory.orm_models import Memory as MemoryORM
    from repoforge_core.memory.orm_models import MemoryCandidate as CandidateORM

    scope_id = uuid4()
    old_mem = MemoryORM(
        id=uuid4(),
        owner_id=uuid4(),
        scope_type="repository",
        scope_id=scope_id,
        memory_type=MemoryType.SEMANTIC,
        status=MemoryStatus.ACTIVE,
        title="订单校验约定",
        content="高可信规范",
        confidence=0.95,
    )
    cand = CandidateORM(
        id=uuid4(),
        run_id=uuid4(),
        owner_id=old_mem.owner_id,
        scope_type="repository",
        scope_id=scope_id,
        proposed_type=MemoryType.SEMANTIC,
        title="订单校验约定",
        content="低可信猜测",
        confidence=0.80,
        status=CandidateStatus.PROPOSED,
    )
    session = _FakeSessionForPromotion(cand, old_mem)
    res = await MemoryPromoter(session=session).validate_and_promote(cand.id)

    assert res.success is False
    assert res.status == CandidateStatus.REJECTED
    assert old_mem.status == MemoryStatus.ACTIVE


# ── 4. 结构化经验沉淀 ────────────────────────────────────────────


def test_build_structured_experience_captures_root_cause_and_repair_lesson() -> None:
    content = _build_structured_experience(
        {
            "objective": "修复负数金额创建订单 Bug",
            "research_result": {"root_cause": "create_order 未检查 total < 0"},
            "code_changes": {"files_modified": ["app/services/order.py"]},
            "repair_count": 2,
            "test_result": {"analysis": {"suggested_fix": "将返回字段 msg 改为 error"}},
            "verification_report": {"verdict": "pass"},
        }
    )
    assert "create_order 未检查 total < 0" in content
    assert "app/services/order.py" in content
    assert "经历 2 轮修复通过" in content
    assert "将返回字段 msg 改为 error" in content


# ── 5. 真·确定性计划校验器 + Scope Drift + 动态 Re-plan ──────────


def test_validate_plan_deterministic_catches_hallucinated_and_forbidden_paths(
    tmp_path: Path,
) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "order.py").write_text("x = 1\n", encoding="utf-8")

    # 1. modify 不存在的文件 → 拦截
    ok, _, errors = validate_plan_deterministic(
        {"changes": [{"path": "app/ghost.py", "action": "modify"}]},
        repo_root=tmp_path,
    )
    assert ok is False
    assert any("不存在" in e for e in errors)

    # 2. 受保护敏感文件或路径穿越 → 拦截
    ok2, _, errors2 = validate_plan_deterministic(
        {"changes": [{"path": ".env", "action": "create"}]},
        repo_root=tmp_path,
    )
    assert ok2 is False
    assert any("安全禁止路径" in e for e in errors2)

    # 3. 真实存在的 modify + 新建 create → 通过
    ok3, changes3, errors3 = validate_plan_deterministic(
        {
            "changes": [
                {"path": "app/order.py", "action": "modify"},
                {"path": "app/new_helper.py", "action": "create"},
            ]
        },
        repo_root=tmp_path,
    )
    assert ok3 is True
    assert errors3 == []
    assert len(changes3) == 2


def test_check_plan_scope_drift_detects_unapproved_modifications() -> None:
    plan = {"changes": [{"path": "app/services/order.py", "action": "modify"}]}
    assert check_plan_scope_drift(plan, ["app/services/order.py"]) == []
    drift = check_plan_scope_drift(plan, ["app/services/order.py", "app/auth.py"])
    assert drift == ["app/auth.py"]


def test_dynamic_replan_routing_triggers_once_when_suspected_file_out_of_plan() -> None:
    state_need_replan: dict[str, Any] = {
        "replan_count": 0,
        "repair_count": 1,
        "implementation_plan": {"changes": [{"path": "app/services/order.py"}]},
        "test_result": {
            "passed": False,
            "analysis": {"suspected_files": ["app/routes/orders.py"]},
        },
    }
    assert should_trigger_replan(state_need_replan) is True
    assert route_after_test(state_need_replan) == "plan_agent"

    # replan_count 达到上限（1）后不再回退 plan_agent，防止死循环
    state_already_replanned = {**state_need_replan, "replan_count": 1}
    assert should_trigger_replan(state_already_replanned) is False
    assert route_after_test(state_already_replanned) == "coding_agent"

    # 若 suspected_files 仍在原计划内，直接走 coding_agent Repair Loop
    state_in_plan = {
        **state_need_replan,
        "test_result": {
            "passed": False,
            "analysis": {"suspected_files": ["app/services/order.py"]},
        },
    }
    assert should_trigger_replan(state_in_plan) is False
    assert route_after_test(state_in_plan) == "coding_agent"
