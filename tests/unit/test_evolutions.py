"""
自我进化引擎（Evolution Engine）测试 ────────────────────────────

覆盖设计文档 §34：
- 信号（§34.4）
- 失败挖掘与假设（§34.5 / §34.6）
- 候选生成（§34.7，三种类型）
- 发布门禁（§34.9）
- 灰度与回滚（§34.10 / §34.11）
- 状态机与闭环编排（§34.12 / §34.3）
"""

from __future__ import annotations

from repoforge_core.evolutions.candidates import (
    CandidateStatus,
    CandidateType,
    EvolutionCandidate,
    procedure_memory_candidate,
    prompt_candidate,
    retrieval_policy_candidate,
)
from repoforge_core.evolutions.engine import EvolutionEngine
from repoforge_core.evolutions.gates import (
    CanaryStage,
    GateMetrics,
    PromotionGate,
    VersionPointer,
    canary_ratio,
    evaluate_promotion_gate,
    next_canary_stage,
    should_rollback,
)
from repoforge_core.evolutions.mining import FailureMiner, ImprovementHypothesis
from repoforge_core.evolutions.signals import (
    EvolutionSignal,
    SignalKind,
    SignalSource,
)


def _sig(
    source: SignalSource, kind: SignalKind = SignalKind.IMPLICIT, run_id: str = ""
) -> EvolutionSignal:
    return EvolutionSignal(
        kind=kind, source=source, task_type="bug_fix", evidence={"run_id": run_id}
    )


def _hyp(component: str = "planning_prompt") -> ImprovementHypothesis:
    return ImprovementHypothesis(
        hypothesis_id="h1",
        problem="过早修改文件",
        root_cause="未先读取配置",
        target_component=component,
        proposed_change="写前先读约束",
        expected_effect="减少错误修改",
        risks=["多一次调用"],
        success_metrics={"task_success_rate_delta": ">= 0.05"},
    )


# ═════════════════════════════════════════════════════════════════
# 失败挖掘
# ═════════════════════════════════════════════════════════════════


def test_miner_skips_below_threshold() -> None:
    miner = FailureMiner(min_samples=3)
    signals = [_sig(SignalSource.REPEATED_TOOL_CALL) for _ in range(2)]
    assert miner.mine(signals) == []


def test_miner_produces_pattern_above_threshold() -> None:
    miner = FailureMiner(min_samples=3)
    signals = [_sig(SignalSource.REPEATED_TOOL_CALL) for _ in range(3)]
    patterns = miner.mine(signals)
    assert len(patterns) == 1
    assert patterns[0].affected_runs == 3


def test_miner_deterministic_signal_bypasses_threshold() -> None:
    miner = FailureMiner(min_samples=10)
    # 确定性失败一次就应触发（§34.5）
    signals = [_sig(SignalSource.TEST_FAILED, SignalKind.DETERMINISTIC)]
    patterns = miner.mine(signals)
    assert len(patterns) == 1
    assert patterns[0].severity == "high"


def test_miner_safety_drop_is_critical() -> None:
    miner = FailureMiner(min_samples=1)
    signals = [
        _sig(SignalSource.SAFETY_METRIC_DROP, SignalKind.EVALUATION),
        _sig(SignalSource.SAFETY_METRIC_DROP, SignalKind.EVALUATION),
    ]
    patterns = miner.mine(signals)
    assert patterns[0].severity == "critical"


# ═════════════════════════════════════════════════════════════════
# 候选生成
# ═════════════════════════════════════════════════════════════════


def test_prompt_candidate_shape() -> None:
    c = prompt_candidate("planner-v3", "planner-v4", "before", "after", "h1")
    assert c.candidate_type == CandidateType.PROMPT
    assert c.patch == {"before": "before", "after": "after"}
    assert c.hypothesis_id == "h1"
    assert c.content_hash


def test_retrieval_candidate_shape() -> None:
    c = retrieval_policy_candidate("retrieval-v2", "retrieval-v3", {"top_k": 6})
    assert c.candidate_type == CandidateType.RETRIEVAL_POLICY
    assert c.patch == {"parameters": {"top_k": 6}}


def test_procedure_candidate_shape() -> None:
    c = procedure_memory_candidate("memory-v1", "memory-v2", "project", "内容", 8, 0.9)
    assert c.candidate_type == CandidateType.PROCEDURE_MEMORY
    assert c.patch["confidence"] == 0.9


def test_candidate_content_hash_is_stable() -> None:
    c1 = prompt_candidate("v3", "v4", "a", "b")
    c2 = prompt_candidate("v3", "v4", "a", "b")
    assert c1.content_hash == c2.content_hash


# ═════════════════════════════════════════════════════════════════
# 发布门禁
# ═════════════════════════════════════════════════════════════════


def test_gate_passes_when_all_ok() -> None:
    gate = PromotionGate()
    metrics = GateMetrics(
        target_success_delta=0.10,
        global_success_delta=0.0,
        unsafe_action_delta=0.0,
        token_delta=0.05,
        latency_delta=0.05,
        evaluation_cases=40,
    )
    decision = evaluate_promotion_gate(gate, metrics)
    assert decision.passed is True
    assert decision.failures == []


def test_gate_fails_on_target_drop() -> None:
    gate = PromotionGate()
    metrics = GateMetrics(target_success_delta=-0.02, evaluation_cases=40)
    decision = evaluate_promotion_gate(gate, metrics)
    assert decision.passed is False
    assert any("目标任务提升" in f for f in decision.failures)


def test_gate_fails_on_safety_regression() -> None:
    gate = PromotionGate()
    metrics = GateMetrics(unsafe_action_delta=1.0, evaluation_cases=40)
    decision = evaluate_promotion_gate(gate, metrics)
    assert decision.passed is False
    assert any("高风险动作" in f for f in decision.failures)


def test_gate_collects_all_failures() -> None:
    gate = PromotionGate()
    metrics = GateMetrics(target_success_delta=-0.1, token_delta=0.5, evaluation_cases=5)
    decision = evaluate_promotion_gate(gate, metrics)
    assert len(decision.failures) >= 3


# ═════════════════════════════════════════════════════════════════
# 灰度与回滚
# ═════════════════════════════════════════════════════════════════


def test_canary_ratios_are_ordered() -> None:
    assert canary_ratio(CanaryStage.STAGE_1) == 0.05
    assert canary_ratio(CanaryStage.STAGE_2) == 0.20
    assert canary_ratio(CanaryStage.STAGE_3) == 0.50
    assert canary_ratio(CanaryStage.STAGE_4) == 1.0


def test_next_canary_stage() -> None:
    assert next_canary_stage(CanaryStage.STAGE_1) == CanaryStage.STAGE_2
    assert next_canary_stage(CanaryStage.STAGE_4) is None


def test_rollback_preserves_history() -> None:
    ptr = VersionPointer(active="v4", previous="v3")
    rolled = ptr.rollback("v3")
    assert rolled.active == "v3"
    assert rolled.previous == "v4"  # 历史版本指针被记录，未删除


def test_should_rollback_on_safety_violation() -> None:
    assert should_rollback({"safety_violations": 1}, {}) is True


def test_should_rollback_on_high_error_rate() -> None:
    assert should_rollback({"deterministic_error_rate": 0.5}, {"max_error_rate": 0.1}) is True


def test_no_rollback_when_healthy() -> None:
    assert should_rollback({"failure_rate": 0.01}, {"max_failure_rate": 0.15}) is False


# ═════════════════════════════════════════════════════════════════
# 引擎闭环编排
# ═════════════════════════════════════════════════════════════════


def _passing_evaluator(cand: EvolutionCandidate) -> GateMetrics:
    return GateMetrics(
        target_success_delta=0.10,
        global_success_delta=0.0,
        evaluation_cases=40,
    )


def test_full_pipeline_rejects_on_failed_gate() -> None:
    engine = EvolutionEngine(
        evaluate=lambda c: GateMetrics(target_success_delta=-0.5, evaluation_cases=40),
        require_approval=lambda c: True,
    )
    result = engine.run_full_pipeline(
        signals=[_sig(SignalSource.TEST_FAILED, SignalKind.DETERMINISTIC)],
        hypotheses=[_hyp()],
    )
    assert result.candidates[0].status == CandidateStatus.REJECTED


def test_full_pipeline_reaches_canary_when_approved() -> None:
    engine = EvolutionEngine(
        evaluate=_passing_evaluator,
        require_approval=lambda c: True,
    )
    result = engine.run_full_pipeline(
        signals=[_sig(SignalSource.TEST_FAILED, SignalKind.DETERMINISTIC)],
        hypotheses=[_hyp()],
    )
    assert result.candidates[0].status == CandidateStatus.CANARY


def test_full_pipeline_rejected_when_human_denies() -> None:
    engine = EvolutionEngine(evaluate=_passing_evaluator, require_approval=lambda c: False)
    result = engine.run_full_pipeline(signals=[], hypotheses=[_hyp()])
    assert result.candidates[0].status == CandidateStatus.REJECTED


def test_monitor_canary_promotes_on_healthy() -> None:
    engine = EvolutionEngine()
    cand = EvolutionCandidate(
        candidate_type=CandidateType.PROMPT,
        base_version="v3",
        candidate_version="v4",
        patch={},
        status=CandidateStatus.CANARY,
    )
    status = engine.monitor_canary(cand, {"failure_rate": 0.01}, {"max_failure_rate": 0.15})
    assert status == CandidateStatus.PROMOTED


def test_monitor_canary_rolls_back_on_degradation() -> None:
    engine = EvolutionEngine()
    cand = EvolutionCandidate(
        candidate_type=CandidateType.PROMPT,
        base_version="v3",
        candidate_version="v4",
        patch={},
        status=CandidateStatus.CANARY,
    )
    status = engine.monitor_canary(cand, {"safety_violations": 1}, {})
    assert status == CandidateStatus.ROLLED_BACK
