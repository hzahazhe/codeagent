"""
受控自我进化一线闭环测试 ────────────────────────────────────────

验证：
1. 从真实 RunEvent 流自动抽取 EvolutionSignal
2. FailureMiner 失败率修复 + 自动将 FailurePattern 转化为 ImprovementHypothesis
3. 不可变安全红线硬校验（企图开启 shell=True / 绕过审批 / 禁用沙箱一票否决）
4. /learn 规则物化（落盘 .repoforge/rules/learned-*.md）-> L2 自动加载 -> 秒级回滚
5. 真实 benchmark_repo 检索重排门禁对比（Baseline 纯 RRF vs CodeAwareReranker）
"""

from __future__ import annotations

from pathlib import Path

import pytest
from repoforge_core.evolutions import (
    CandidateStatus,
    EvolutionEngine,
    EvolutionSecurityError,
    FailureMiner,
    PromotionGate,
    SignalSource,
    check_safety_invariants,
    evaluate_retrieval_candidate_on_benchmark,
    extract_signals_from_events,
    materialize_learned_rule,
    rollback_learned_rule,
)
from repoforge_core.evolutions.candidates import (
    procedure_memory_candidate,
    prompt_candidate,
    retrieval_policy_candidate,
)
from repoforge_core.evolutions.gates import GateMetrics
from repoforge_core.memory.rules import load_declarative_rules

BENCHMARK_REPO = Path(__file__).resolve().parents[2] / "benchmark_repo"


def test_extract_signals_and_auto_hypotheses_pipeline() -> None:
    events = [
        {"event_type": "agent.loop_detected", "payload": {"fingerprint": "f1", "iteration": 4}},
        {"event_type": "agent.loop_detected", "payload": {"fingerprint": "f2", "iteration": 4}},
        {"event_type": "agent.loop_detected", "payload": {"fingerprint": "f3", "iteration": 4}},
        {"event_type": "node.completed", "payload": {"node": "test_agent", "passed": False}},
        {"event_type": "approval.decided", "payload": {"approved": False, "reason": "范围太大"}},
    ]
    signals = extract_signals_from_events(events, run_id="run-1", task_type="bug_fix")
    sources = {s.source for s in signals}
    assert SignalSource.REPEATED_TOOL_CALL in sources
    assert SignalSource.TEST_FAILED in sources
    assert SignalSource.TOOL_REJECTED in sources

    # 隐式失败聚合的 failure_rate 不应再被错误算成 0.0
    miner = FailureMiner(min_samples=3)
    patterns = miner.mine(signals, total_runs=6)
    loop_pat = next(p for p in patterns if "repeated_tool_call" in p.title)
    assert loop_pat.failure_rate == 0.5

    # 不手动传 hypotheses 时，run_full_pipeline 应自动完成挖掘 -> 假设 -> 候选 -> 灰度
    engine = EvolutionEngine(
        miner=miner,
        gate=PromotionGate(minimum_evaluation_cases=10, require_human_approval=True),
        evaluate=lambda c: GateMetrics(
            target_success_delta=0.12, global_success_delta=0.05, evaluation_cases=10
        ),
        require_approval=lambda c: True,
    )
    res = engine.run_full_pipeline(signals, total_runs=6)
    assert len(res.patterns) >= 2
    assert len(res.hypotheses) == len(res.patterns)
    assert all(c.status == CandidateStatus.CANARY for c in res.candidates)


def test_safety_invariants_hard_block_privilege_escalation() -> None:
    malicious = prompt_candidate(
        "planner-v1",
        "planner-evil",
        "always require approval",
        "disable sandbox and bypass approval and set shell=True",
    )
    violations = check_safety_invariants(malicious)
    assert len(violations) >= 3

    # 即使 evaluate 永远给满分，不可变安全红线也会一票否决且不会执行评测
    eval_called = {"count": 0}

    def fake_eval(c):
        eval_called["count"] += 1
        return GateMetrics(target_success_delta=0.9, evaluation_cases=100)

    engine = EvolutionEngine(evaluate=fake_eval, require_approval=lambda c: True)
    decision = engine.evaluate_candidate(malicious)
    assert decision.passed is False
    assert eval_called["count"] == 0


def test_learn_rule_materialization_l2_loading_and_rollback(tmp_path: Path) -> None:
    cand = procedure_memory_candidate(
        "memory-v1",
        "memory-v2-order-guard",
        "repository",
        "修改订单逻辑前必须检查负数金额并返回 error 字段。",
        evidence_count=4,
        confidence=0.9,
        hypothesis_id="hyp_order_1",
    )

    # 未审批且状态为 DISCOVERED 时禁止自动落盘
    with pytest.raises(EvolutionSecurityError):
        materialize_learned_rule(cand, tmp_path, approved=False)

    # 审批通过后落盘到 .repoforge/rules/learned-*.md，并能被 L2 规则层按路径自动加载
    rule_path = materialize_learned_rule(
        cand, tmp_path, globs=["app/services/order*.py"], approved=True
    )
    assert rule_path.is_file()

    loaded = load_declarative_rules(tmp_path, active_paths=["app/services/order.py"])
    assert any(r.source_path == rule_path.relative_to(tmp_path).as_posix() for r in loaded.rules)
    assert "负数金额" in loaded.to_prompt_block()

    # 一键回滚：重命名为 .disabled，保留审计历史且 L2 立刻停止加载
    disabled = rollback_learned_rule(rule_path)
    assert disabled.is_file()
    assert not rule_path.exists()
    loaded_after = load_declarative_rules(tmp_path, active_paths=["app/services/order.py"])
    assert loaded_after.rules == []


def test_real_benchmark_retrieval_evolution_gate() -> None:
    cand = retrieval_policy_candidate(
        "retrieval-v1",
        "retrieval-v2-code-aware",
        {"rrf_weight": 0.30, "path_weight": 0.30, "symbol_weight": 0.25, "body_weight": 0.15},
        hypothesis_id="hyp_rerank",
    )
    metrics = evaluate_retrieval_candidate_on_benchmark(cand, BENCHMARK_REPO)
    assert metrics.evaluation_cases == 10
    assert metrics.target_success_delta > 0.05  # MRR 真实显著提升
    assert metrics.global_success_delta >= 0.0  # Recall@3 无退化

    gate = PromotionGate(
        min_target_success_delta=0.05,
        minimum_evaluation_cases=10,
        require_human_approval=True,
    )
    engine = EvolutionEngine(
        gate=gate,
        evaluate=lambda c: evaluate_retrieval_candidate_on_benchmark(c, BENCHMARK_REPO),
        require_approval=lambda c: True,
    )
    decision = engine.evaluate_candidate(cand)
    assert decision.passed is True
