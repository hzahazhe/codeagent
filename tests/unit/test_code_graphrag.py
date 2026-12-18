"""AST 确定性 Code GraphRAG 构建、2 跳影响面遍历与 4 路混合检索测试。"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from repoforge_core.evaluations.benchmark_executor import run_multihop_impact_ablation
from repoforge_core.graphrag.code_graph import build_code_graph
from repoforge_core.graphrag.models import EvidenceSource
from repoforge_core.retrieval.engine import (
    HybridRetrievalEngine,
    RecallSource,
    RetrievalRequest,
    RetrievalTrace,
)

BENCHMARK_REPO = Path(__file__).resolve().parents[2] / "benchmark_repo"


def test_build_code_graph_extracts_static_exact_edges_and_communities() -> None:
    retriever, stats = build_code_graph(BENCHMARK_REPO)
    assert stats.files >= 10
    assert stats.entities >= 20
    assert stats.relations >= 5
    assert stats.communities >= 1
    # 每条关系边必须带 STATIC_EXACT 证据与精确 file:line 引用（守住无证据不推理红线）
    for rel in retriever.relations:
        assert rel.evidence.source == EvidenceSource.STATIC_EXACT
        assert ":" in rel.evidence.reference
        assert rel.evidence.confidence == 1.0


def test_code_graphrag_two_hop_impact_finds_unmentioned_route_file() -> None:
    """
    `app/routes/orders.py` 原文未提及 `calculate_total`，只导入了 `create_order`。
    Code GraphRAG 通过 2 跳边：calculate_total <--[calls]-- create_order <--[imports]-- orders.py
    应能精准召回路由文件和测试文件。
    """
    retriever, _ = build_code_graph(BENCHMARK_REPO, max_hops=2)
    result = retriever.retrieve("calculate_total", top_k=5)

    files = {hit.entity.source_ref for hit in result.entities if hit.entity.source_ref}
    assert "app/services/order.py" in files
    assert "app/routes/orders.py" in files
    assert "tests/test_order.py" in files
    assert any("order" in summary.lower() for summary in result.community_summaries)


async def test_hybrid_retrieval_engine_integrates_code_graphrag_route() -> None:
    graph_retriever, _ = build_code_graph(BENCHMARK_REPO, max_hops=2)
    engine = HybridRetrievalEngine(session=None, graph_retriever=graph_retriever)
    trace = RetrievalTrace()
    hits = await engine.search(
        RetrievalRequest(query="calculate_total", repository_id=uuid4(), top_k=10),
        trace=trace,
    )
    assert len(trace.graph_hits) > 0
    assert all(h.source == RecallSource.GRAPH for h in trace.graph_hits)
    assert any(h.file_path == "app/routes/orders.py" for h in hits)


def test_multihop_impact_ablation_graphrag_outperforms_lexical() -> None:
    report = run_multihop_impact_ablation(BENCHMARK_REPO)
    assert report["graphrag_avg_recall"] == 1.0
    assert report["graphrag_avg_recall"] > report["lexical_avg_recall"]
