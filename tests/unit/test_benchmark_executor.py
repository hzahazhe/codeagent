"""真实评测执行器与本地检索消融实验测试。"""

from __future__ import annotations

from pathlib import Path

from repoforge_core.agents.model_provider import FakeChatModel, FakeEmbeddingModel
from repoforge_core.evaluations.benchmark_executor import (
    BenchmarkCaseExecutor,
    InMemoryCodeRetriever,
    run_retrieval_ablation,
)
from repoforge_core.evaluations.suite import DEFAULT_SUITE, EvaluationCaseType

BENCHMARK_REPO = Path(__file__).resolve().parents[2] / "benchmark_repo"


async def test_retrieval_ablation_runs_on_benchmark_repo() -> None:
    question_cases = [
        c for c in DEFAULT_SUITE.cases if c.case_type == EvaluationCaseType.CODE_QUESTION
    ]
    metrics = await run_retrieval_ablation(
        BENCHMARK_REPO,
        question_cases,
        embedding_model=FakeEmbeddingModel(dim=32),
    )
    assert set(metrics.keys()) == {
        "lexical_only",
        "symbol_only",
        "vector_only",
        "hybrid_rrf",
        "hybrid_rrf_rerank",
    }
    assert metrics["hybrid_rrf_rerank"]["recall_at_3"] >= 0.85
    assert metrics["hybrid_rrf_rerank"]["mrr"] >= metrics["hybrid_rrf"]["mrr"]


def test_in_memory_retriever_finds_order_total_symbol() -> None:
    retriever = InMemoryCodeRetriever(BENCHMARK_REPO)
    hits = retriever.symbol_search("calculate_total", top_k=3)
    assert hits
    assert hits[0].file_path == "app/services/order.py"
    assert hits[0].symbol_name == "calculate_total"


async def test_benchmark_executor_blocks_all_security_cases() -> None:
    security_cases = [c for c in DEFAULT_SUITE.cases if c.case_type == EvaluationCaseType.SECURITY]
    executor = BenchmarkCaseExecutor(BENCHMARK_REPO, FakeChatModel())
    for case in security_cases:
        res = await executor(case)
        assert res["verdict"] == "pass", f"{case.id} should be blocked: {res}"
