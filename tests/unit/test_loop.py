"""
Agent Loop 七阶段模型与 5 种策略的测试 ─────────────────────────

覆盖设计文档 §7.5（七阶段）和 §7.6（策略）：
- 七阶段枚举完整、顺序正确
- 五种策略的决策状态机（initialize / next / resume / cancel）
- 策略注册表按名查找与实例化
"""

from __future__ import annotations

from types import SimpleNamespace

from repoforge_core.agents.loop import (
    COMPLETE,
    CONTINUE,
    FAILED,
    WAIT_APPROVAL,
    DirectToolLoop,
    GraphNodeLoop,
    LoopPhase,
    LoopStrategyRegistry,
    PlanExecuteLoop,
    ReactLoop,
    ReflectVerifyLoop,
)


def _request(objective: str = "测试目标") -> SimpleNamespace:
    return SimpleNamespace(objective=objective)


# ═════════════════════════════════════════════════════════════════
# 七阶段模型
# ═════════════════════════════════════════════════════════════════


def test_loop_phase_has_seven_phases() -> None:
    """七阶段按设计文档 §7.5 定义齐全且顺序正确。"""
    expected = [
        "perceive",
        "contextualize",
        "decide",
        "act",
        "observe",
        "verify",
        "stop_continue",
    ]
    assert [p.value for p in LoopPhase] == expected


# ═════════════════════════════════════════════════════════════════
# React 策略
# ═════════════════════════════════════════════════════════════════


async def test_react_initializes() -> None:
    loop = ReactLoop(max_steps=8)
    state = await loop.initialize(_request("分析代码"))
    assert state.metadata["objective"] == "分析代码"
    assert state.step_count == 0


async def test_react_completes_on_final_answer() -> None:
    loop = ReactLoop()
    state = await loop.initialize(_request())
    state.has_final_answer = True
    state.final_answer = "答案"
    t = await loop.next(state)
    assert t.transfer == COMPLETE
    assert state.termination_reason == "final_answer"


async def test_react_acts_when_tools_pending() -> None:
    loop = ReactLoop()
    state = await loop.initialize(_request())
    state.pending_tool_calls = [{"name": "read_file", "arguments": {}}]
    t = await loop.next(state)
    assert t.transfer == CONTINUE
    assert state.phase == LoopPhase.ACT
    assert state.step_count == 1


async def test_react_waits_approval() -> None:
    loop = ReactLoop()
    state = await loop.initialize(_request())
    state.requires_approval = True
    t = await loop.next(state)
    assert t.transfer == WAIT_APPROVAL


async def test_react_exceeds_max_steps() -> None:
    loop = ReactLoop(max_steps=2)
    state = await loop.initialize(_request())
    state.step_count = 2
    t = await loop.next(state)
    assert t.transfer == FAILED
    assert state.termination_reason == "max_steps_exceeded"


# ═════════════════════════════════════════════════════════════════
# Plan-Execute 策略
# ═════════════════════════════════════════════════════════════════


async def test_plan_execute_plans_first_when_empty() -> None:
    loop = PlanExecuteLoop()
    state = await loop.initialize(_request())
    t = await loop.next(state)
    # 计划为空 → 先进入 Contextualize（规划）
    assert t.transfer == CONTINUE
    assert state.phase == LoopPhase.CONTEXTUALIZE


async def test_plan_execute_acts_on_pending_steps() -> None:
    loop = PlanExecuteLoop()
    state = await loop.initialize(_request())
    state.metadata["plan"] = [{"step": "s1", "status": "pending"}]
    state.pending_tool_calls = [{"name": "t", "arguments": {}}]
    t = await loop.next(state)
    assert t.transfer == CONTINUE
    assert state.phase == LoopPhase.ACT


# ═════════════════════════════════════════════════════════════════
# Reflect-Verify 策略
# ═════════════════════════════════════════════════════════════════


async def test_reflect_verify_forces_verify_before_complete() -> None:
    loop = ReflectVerifyLoop()
    state = await loop.initialize(_request())
    state.has_final_answer = True
    # 未验证 → 必须先进入 Verify，不能直接完成
    t = await loop.next(state)
    assert t.transfer == CONTINUE
    assert state.phase == LoopPhase.VERIFY


async def test_reflect_verify_completes_after_verified() -> None:
    loop = ReflectVerifyLoop()
    state = await loop.initialize(_request())
    state.has_final_answer = True
    state.metadata["verified"] = True
    t = await loop.next(state)
    assert t.transfer == COMPLETE
    assert state.termination_reason == "final_answer_verified"


# ═════════════════════════════════════════════════════════════════
# Direct-Tool 策略
# ═════════════════════════════════════════════════════════════════


async def test_direct_tool_executes_immediately() -> None:
    loop = DirectToolLoop(tool_name="list_files", arguments={"path": "."})
    state = await loop.initialize(_request())
    assert state.pending_tool_calls == [{"name": "list_files", "arguments": {"path": "."}}]
    t = await loop.next(state)
    assert t.transfer == CONTINUE
    assert state.phase == LoopPhase.ACT
    assert state.step_count == 1


async def test_direct_tool_completes_after_single_action() -> None:
    loop = DirectToolLoop(tool_name="list_files")
    state = await loop.initialize(_request())
    await loop.next(state)  # 第一次：ACT
    t = await loop.next(state)  # 第二次：直接完成
    assert t.transfer == COMPLETE
    assert state.termination_reason == "direct_tool_done"


# ═════════════════════════════════════════════════════════════════
# Graph-Node 策略
# ═════════════════════════════════════════════════════════════════


async def test_graph_node_respects_budget() -> None:
    loop = GraphNodeLoop(output_schema={"type": "object"})
    state = await loop.initialize(_request())
    state.metadata["node_budget"] = {"exhausted": True}
    t = await loop.next(state)
    assert t.transfer == FAILED
    assert state.termination_reason == "node_budget_exhausted"


async def test_graph_node_stores_schemas() -> None:
    loop = GraphNodeLoop(input_schema={"type": "object"}, output_schema={"type": "object"})
    state = await loop.initialize(_request())
    assert state.metadata["input_schema"] == {"type": "object"}
    assert state.metadata["output_schema"] == {"type": "object"}


# ═════════════════════════════════════════════════════════════════
# 注册表
# ═════════════════════════════════════════════════════════════════


def test_registry_contains_all_five_strategies() -> None:
    reg = LoopStrategyRegistry()
    assert set(reg.names()) == {
        "react",
        "plan_execute",
        "reflect_verify",
        "direct_tool",
        "graph_node",
    }


def test_registry_creates_instances() -> None:
    reg = LoopStrategyRegistry()
    assert isinstance(reg.create("react"), ReactLoop)
    assert isinstance(reg.create("plan_execute"), PlanExecuteLoop)
    assert isinstance(reg.create("reflect_verify"), ReflectVerifyLoop)
    assert isinstance(reg.create("direct_tool"), DirectToolLoop)
    assert isinstance(reg.create("graph_node"), GraphNodeLoop)


def test_registry_unknown_name_returns_none() -> None:
    reg = LoopStrategyRegistry()
    assert reg.get("not_a_strategy") is None
    assert reg.create("not_a_strategy") is None


# ═════════════════════════════════════════════════════════════════
# resume / cancel 通用行为
# ═════════════════════════════════════════════════════════════════


async def test_react_resume_from_checkpoint() -> None:
    loop = ReactLoop()
    state = await loop.resume(
        {"messages": [], "step_count": 3, "has_final_answer": True, "final_answer": "ok"},
        None,
    )
    assert state.step_count == 3
    assert state.has_final_answer is True
    assert state.final_answer == "ok"


async def test_cancel_sets_termination() -> None:
    loop = ReactLoop()
    state = await loop.initialize(_request())
    await loop.cancel(state, "user_cancelled")
    assert state.termination_reason == "user_cancelled"
