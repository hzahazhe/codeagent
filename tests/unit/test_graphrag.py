"""GraphRAG 子系统单元测试。"""

from __future__ import annotations

from uuid import uuid4

from repoforge_core.graphrag import (
    ControlledExtractor,
    EdgeEvidence,
    EvidenceSource,
    GraphEntity,
    GraphRelation,
    GraphRetriever,
    RelationType,
    deduplicate_entities,
    deduplicate_relations,
    detect_communities,
)
from repoforge_core.graphrag.community import CommunitySummarizer

# ═════════════════════════════════════════════════════════════════
# 模型
# ═════════════════════════════════════════════════════════════════


def test_entity_and_relation_basic() -> None:
    e = GraphEntity(name="create_order", entity_type="function")
    r = GraphRelation(
        source_id=e.id,
        target_id=uuid4(),
        relation_type=RelationType.CALLS,
        evidence=EdgeEvidence(
            source=EvidenceSource.STATIC_EXACT, reference="file.py:10", confidence=0.9
        ),
    )
    assert r.evidence.source == EvidenceSource.STATIC_EXACT
    assert r.evidence.reference == "file.py:10"


# ═════════════════════════════════════════════════════════════════
# 受控抽取器
# ═════════════════════════════════════════════════════════════════


async def _fake_extract(text, source, reference):
    """伪造的 LLM 抽取回调：返回一对实体 + 一条带证据的关系。"""
    a = GraphEntity(id=uuid4(), name="Order", entity_type="class")
    b = GraphEntity(id=uuid4(), name="Payment", entity_type="class")
    rel = GraphRelation(
        id=uuid4(),
        source_id=a.id,
        target_id=b.id,
        relation_type=RelationType.DEPENDS_ON,
        evidence=EdgeEvidence(source=source, reference=reference, confidence=0.9),
    )
    return [a, b], [rel]


async def test_extract_happy_path() -> None:
    extractor = ControlledExtractor(_fake_extract)
    result = await extractor.extract("订单依赖支付", EvidenceSource.MEMORY_VERIFIED, "mem-1")
    assert len(result.entities) == 2
    assert len(result.relations) == 1
    assert result.dropped_no_evidence == 0
    assert result.dropped_low_confidence == 0


async def test_extract_no_callback_returns_empty() -> None:
    extractor = ControlledExtractor(extract_callback=None)
    result = await extractor.extract("任意文本", EvidenceSource.MEMORY_VERIFIED, "mem-1")
    assert result.entities == []
    assert result.relations == []


async def _extract_no_evidence(text, source, reference):
    a = GraphEntity(id=uuid4(), name="A", entity_type="concept")
    b = GraphEntity(id=uuid4(), name="B", entity_type="concept")
    rel = GraphRelation(
        source_id=a.id,
        target_id=b.id,
        relation_type=RelationType.RELATED_TO,
        evidence=EdgeEvidence(source=source, reference="", confidence=0.9),
    )
    return [a, b], [rel]


async def test_extract_drops_relation_without_reference() -> None:
    extractor = ControlledExtractor(_extract_no_evidence)
    result = await extractor.extract("A 和 B 相关", EvidenceSource.MEMORY_VERIFIED, "")
    assert len(result.entities) == 2
    assert len(result.relations) == 0
    assert result.dropped_no_evidence == 1


async def _extract_low_confidence(text, source, reference):
    a = GraphEntity(id=uuid4(), name="A", entity_type="concept")
    b = GraphEntity(id=uuid4(), name="B", entity_type="concept")
    rel = GraphRelation(
        source_id=a.id,
        target_id=b.id,
        relation_type=RelationType.RELATED_TO,
        evidence=EdgeEvidence(source=source, reference=reference, confidence=0.1),
    )
    return [a, b], [rel]


async def test_extract_drops_low_confidence_relation() -> None:
    extractor = ControlledExtractor(_extract_low_confidence)
    result = await extractor.extract("A B", EvidenceSource.MEMORY_VERIFIED, "mem-1")
    assert len(result.relations) == 0
    assert result.dropped_low_confidence == 1


async def _extract_dangling_edge(text, source, reference):
    """关系引用了不存在的实体。"""
    a = GraphEntity(id=uuid4(), name="A", entity_type="concept")
    rel = GraphRelation(
        source_id=a.id,
        target_id=uuid4(),  # 不存在
        relation_type=RelationType.RELATED_TO,
        evidence=EdgeEvidence(source=source, reference=reference, confidence=0.9),
    )
    return [a], [rel]


async def test_extract_drops_dangling_edge() -> None:
    extractor = ControlledExtractor(_extract_dangling_edge)
    result = await extractor.extract("A", EvidenceSource.MEMORY_VERIFIED, "mem-1")
    assert len(result.relations) == 0
    assert result.dropped_no_evidence == 1


# ═════════════════════════════════════════════════════════════════
# 去重
# ═════════════════════════════════════════════════════════════════


def test_deduplicate_entities() -> None:
    e1 = GraphEntity(name="Order", entity_type="class", description="")
    e2 = GraphEntity(name="Order", entity_type="class", description="订单")
    result = deduplicate_entities([e1, e2])
    assert len(result) == 1
    assert result[0].description == "订单"


def test_deduplicate_relations_keeps_higher_confidence() -> None:
    a = uuid4()
    b = uuid4()
    r1 = GraphRelation(
        source_id=a,
        target_id=b,
        relation_type=RelationType.CALLS,
        evidence=EdgeEvidence(source=EvidenceSource.STATIC_INFERRED, reference="x", confidence=0.5),
    )
    r2 = GraphRelation(
        source_id=a,
        target_id=b,
        relation_type=RelationType.CALLS,
        evidence=EdgeEvidence(source=EvidenceSource.STATIC_EXACT, reference="y", confidence=0.9),
    )
    result = deduplicate_relations([r1, r2])
    assert len(result) == 1
    assert result[0].evidence.confidence == 0.9


# ═════════════════════════════════════════════════════════════════
# 社区检测
# ═════════════════════════════════════════════════════════════════


def test_detect_communities_groups_linked_entities() -> None:
    # 三个实体：A-B-C 相连，D 孤立
    a = GraphEntity(id=uuid4(), name="A")
    b = GraphEntity(id=uuid4(), name="B")
    c = GraphEntity(id=uuid4(), name="C")
    d = GraphEntity(id=uuid4(), name="D")
    rels = [
        GraphRelation(
            source_id=a.id,
            target_id=b.id,
            relation_type=RelationType.CALLS,
            evidence=EdgeEvidence(source=EvidenceSource.STATIC_EXACT, reference="x"),
        ),
        GraphRelation(
            source_id=b.id,
            target_id=c.id,
            relation_type=RelationType.CALLS,
            evidence=EdgeEvidence(source=EvidenceSource.STATIC_EXACT, reference="x"),
        ),
    ]
    result = detect_communities([a, b, c, d], rels)
    # A/B/C 应该在同一社区，D 单独
    assert len(result.communities) == 2
    big = max(result.communities, key=lambda cm: len(cm.entity_ids))
    assert big.entity_ids == {a.id, b.id, c.id}


def test_detect_communities_empty() -> None:
    result = detect_communities([], [])
    assert result.communities == []


# ═════════════════════════════════════════════════════════════════
# 图遍历检索器
# ═════════════════════════════════════════════════════════════════


def _build_graph():
    order = GraphEntity(
        id=uuid4(), name="OrderService", entity_type="class", description="订单服务"
    )
    payment = GraphEntity(
        id=uuid4(), name="PaymentService", entity_type="class", description="支付服务"
    )
    cart = GraphEntity(id=uuid4(), name="CartService", entity_type="class", description="购物车")
    # Order -> Payment（一跳），Payment -> Cart（两跳）
    rels = [
        GraphRelation(
            source_id=order.id,
            target_id=payment.id,
            relation_type=RelationType.CALLS,
            evidence=EdgeEvidence(source=EvidenceSource.STATIC_EXACT, reference="a.py:1"),
        ),
        GraphRelation(
            source_id=payment.id,
            target_id=cart.id,
            relation_type=RelationType.CALLS,
            evidence=EdgeEvidence(source=EvidenceSource.STATIC_EXACT, reference="b.py:1"),
        ),
    ]
    return [order, payment, cart], rels


def test_retrieve_two_hop_bfs() -> None:
    entities, rels = _build_graph()
    retriever = GraphRetriever(entities=entities, relations=rels, max_hops=2)
    result = retriever.retrieve(query="OrderService")
    # 命中 Order，然后两跳内到达 Payment 和 Cart
    names = {e.entity.name for e in result.entities}
    assert names == {"OrderService", "PaymentService", "CartService"}
    assert len(result.relations) == 2


def test_retrieve_max_hops_one() -> None:
    entities, rels = _build_graph()
    retriever = GraphRetriever(entities=entities, relations=rels, max_hops=1)
    result = retriever.retrieve(query="OrderService")
    names = {e.entity.name for e in result.entities}
    # 一跳只能到 Payment，到不了 Cart
    assert names == {"OrderService", "PaymentService"}


def test_retrieve_no_match() -> None:
    entities, rels = _build_graph()
    retriever = GraphRetriever(entities=entities, relations=rels, max_hops=2)
    result = retriever.retrieve(query="完全不相关")
    assert result.entities == []


async def _summarize(members, relations):
    names = ", ".join(e.name for e in members)
    return f"社区包含: {names}"


async def test_retrieve_returns_community_summary() -> None:
    entities, rels = _build_graph()
    # 先检测社区，再摘要
    detection = detect_communities(entities, rels)
    summarizer = CommunitySummarizer(_summarize)
    communities = await summarizer.summarize(detection.communities, entities, rels)

    retriever = GraphRetriever(
        entities=entities, relations=rels, communities=communities, max_hops=2
    )
    result = retriever.retrieve(query="OrderService")
    # 命中的实体所在社区有摘要
    assert len(result.community_summaries) >= 1


def test_graph_hit_context_text() -> None:
    entities, rels = _build_graph()
    retriever = GraphRetriever(entities=entities, relations=rels, max_hops=2)
    result = retriever.retrieve(query="OrderService")
    text = result.to_context_text()
    assert "OrderService" in text
    assert "PaymentService" in text


# ═════════════════════════════════════════════════════════════════
# 检索引擎接入
# ═════════════════════════════════════════════════════════════════


def test_hybrid_engine_graph_route_registered() -> None:
    from repoforge_core.retrieval.engine import (
        HybridRetrievalEngine,
        RecallSource,
        RetrievalTrace,
    )

    assert RecallSource.GRAPH in HybridRetrievalEngine.ROUTE_WEIGHTS
    trace = RetrievalTrace()
    assert "graph" in trace.summary()


def test_hybrid_engine_without_graph_retriever_skips() -> None:
    """未注入 graph_retriever 时，graph 召回返回空，不影响其它路。"""
    import asyncio

    from repoforge_core.retrieval.engine import HybridRetrievalEngine, RetrievalRequest

    engine = HybridRetrievalEngine(session=None, graph_retriever=None)
    request = RetrievalRequest(query="test", repository_id=uuid4())

    # session=None 时三路都返回空，graph 也应返回空
    result = asyncio.run(engine.search(request))
    assert result == []
