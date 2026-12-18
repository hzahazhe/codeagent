"""
记忆检索测试 ───────────────────────────────────────────────────

真实的多路召回需要 Postgres（全文检索 + pgvector），这里只测
**不依赖数据库的那部分逻辑**——恰恰是以前最容易被写成"静默返回空"的部分：

1. 没注入 session 时必须"干净地降级"，而不是抛异常
   （否则图逻辑在没有数据库的单测里就跑不起来）；
2. RRF 打分要符合权重设计：精确命中 > 关键词命中 > 近期；
3. token 估算对中文要敏感（用 4 字符/token 会严重低估中文用量）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from repoforge_core.memory.models import (
    CandidateStatus,
    MemoryQuery,
    MemoryStatus,
    MemoryType,
)
from repoforge_core.memory.retrieval import (
    MemoryPromoter,
    MemoryRetriever,
    _content_hash,
    _estimate_tokens,
    _find_secret,
    _normalize_key,
    _to_domain,
)


@pytest.mark.asyncio
async def test_search_without_session_degrades_cleanly() -> None:
    """没有数据库连接时返回空结果，而不是抛异常。"""
    retriever = MemoryRetriever()
    result = await retriever.search(MemoryQuery(owner_id=uuid4(), text="订单金额"))

    assert result.memories == []
    assert result.query.text == "订单金额"
    assert result.routes_used == []


def test_rrf_weights_prefer_exact_match() -> None:
    """
    同一排名下，精确命中应该比关键词命中得分更高。

    这就是"权重"的意义：如果两条记忆分别被不同路由排到第 1，
    我们更相信精确匹配那条。
    """
    retriever = MemoryRetriever()

    exact = retriever.rrf_score({"exact": 1})
    lexical = retriever.rrf_score({"lexical": 1})
    recent = retriever.rrf_score({"recent": 1})

    assert exact > lexical > recent


def test_rrf_rewards_multiple_routes() -> None:
    """被两条路由同时召回的，分数应高于只被一条召回的。"""
    retriever = MemoryRetriever()

    both = retriever.rrf_score({"exact": 3, "lexical": 3})
    single = retriever.rrf_score({"exact": 3})

    assert both > single


def test_rrf_decays_with_rank() -> None:
    """排名越靠后分数越低（平滑衰减，不会断崖）。"""
    retriever = MemoryRetriever()
    assert retriever.rrf_score({"lexical": 1}) > retriever.rrf_score({"lexical": 10})


def test_token_estimate_handles_cjk() -> None:
    """中文按 ~1.5 字符/token 估，不能被 4 字符/token 低估。"""
    chinese = "订单金额不能为负数" * 10  # 90 个中文字
    english = "order amount" * 10  # 约 120 个英文字符

    chinese_tokens = _estimate_tokens(chinese)
    english_tokens = _estimate_tokens(english)

    # 中文 token 数应接近字符数/1.5，而不是字符数/4
    assert chinese_tokens > len(chinese) / 2
    # 英文比中文"更省 token"（同样信息量下字符更多但 token 更少）
    assert english_tokens < chinese_tokens


def test_token_estimate_empty() -> None:
    assert _estimate_tokens("") == 0


def test_to_domain_maps_orm_fields() -> None:
    """
    ORM 行 → 领域对象的映射必须逐字段对应。

    漏字段的后果很隐蔽：比如忘了 `content`，
    检索能命中但注入 prompt 的内容是空字符串，Agent 就像"看到了一条空记忆"。
    """

    class FakeRow:
        id = uuid4()
        owner_id = uuid4()
        scope_type = "repository"
        scope_id = uuid4()
        repository_id = uuid4()
        memory_type = MemoryType.SEMANTIC
        status = MemoryStatus.ACTIVE
        title = "订单金额校验"
        content = "负数金额要抛 ValueError"
        tags = ["order", "validation"]
        confidence = 0.9
        importance = 0.7
        valid_from_revision = "abc123"
        valid_until_revision = None
        expires_at = None
        supersedes_id = None
        content_hash = "deadbeef"
        created_at = datetime.now(UTC)
        updated_at = datetime.now(UTC)

    memory = _to_domain(FakeRow())

    assert memory.title == "订单金额校验"
    assert memory.content == "负数金额要抛 ValueError"
    assert memory.memory_type is MemoryType.SEMANTIC
    assert memory.status is MemoryStatus.ACTIVE
    assert memory.tags == ["order", "validation"]
    assert memory.confidence == pytest.approx(0.9)


# ═════════════════════════════════════════════════════════════════
# 记忆晋升器（MemoryPromoter）的纯逻辑测试
# ═════════════════════════════════════════════════════════════════
#
# 完整的晋升链路需要 Postgres（会话 + pgvector），这里测的是
# promoter 的核心校验逻辑——secret 扫描、去重键、自动晋升阈值。
# 这些是"记忆可信"的第一道防线，与是否连数据库无关。


def test_find_secret_detects_common_credentials() -> None:
    """密钥扫描要能识别常见的 AK/SK、私钥、sk- 开头的 token。"""
    assert _find_secret("AKIAABCDEFGHIJKLMNOP") == "AWS Access Key"
    assert _find_secret("-----BEGIN RSA PRIVATE KEY-----") == "Private Key"
    assert _find_secret("用 sk-abcdefghijklmnopqrstuvwxyz123456 调用") == "API Key 形如 sk-"


def test_find_secret_ignores_normal_text() -> None:
    """正常的技术内容不应被误判为密钥。"""
    assert _find_secret("订单金额不能为负数，需要在校验层抛 ValueError") is None
    assert _find_secret("使用 UTC 存储时间，统一时区") is None


def test_content_hash_is_stable_and_distinct() -> None:
    """内容哈希：相同内容相同哈希，不同内容不同哈希。"""
    assert _content_hash("hello") == _content_hash("hello")
    assert _content_hash("hello") != _content_hash("world")


def test_normalize_key_folds_whitespace_and_case() -> None:
    """标准化键要折叠大小写、空白和标点，用于近似去重。"""
    a = _normalize_key("使用 UTC 存储时间")
    b = _normalize_key("使用 UTC 存储时间 ")  # 尾部多空格
    c = _normalize_key("使用UTC存储时间")  # 去掉空格
    assert a == b == c
    # 不同内容不能归一化到一起
    assert _normalize_key("使用本地时间") != a


def test_can_auto_promote_thresholds() -> None:
    """自动晋升阈值按类型区分，冲突则一律不自动晋升。"""
    # Semantic 需要 >= 0.8
    assert MemoryPromoter.can_auto_promote(MemoryType.SEMANTIC, 0.8, False, False)
    assert not MemoryPromoter.can_auto_promote(MemoryType.SEMANTIC, 0.79, False, False)
    # Episodic 阈值更低（0.7）
    assert MemoryPromoter.can_auto_promote(MemoryType.EPISODIC, 0.7, False, False)
    # 有冲突时，无论置信度多高都不能自动晋升
    assert not MemoryPromoter.can_auto_promote(MemoryType.SEMANTIC, 0.99, True, False)


def test_preference_requires_explicit_user_statement() -> None:
    """偏好记忆必须来自用户明确表达，不能从行为推断。"""
    # 用户明确表达 → 可以自动晋升
    assert MemoryPromoter.can_auto_promote(
        MemoryType.PREFERENCE, 0.3, False, is_preference_from_inference=False
    )
    # 从行为推断 → 不能自动晋升（要人工确认）
    assert not MemoryPromoter.can_auto_promote(
        MemoryType.PREFERENCE, 0.99, False, is_preference_from_inference=True
    )


@pytest.mark.asyncio
async def test_promote_without_session_degrades_cleanly() -> None:
    """没有数据库会话时，晋升器应干净地返回"未启用"，而不是抛异常。"""
    promoter = MemoryPromoter()
    result = await promoter.validate_and_promote(uuid4())
    assert result.success is False
    assert result.status == CandidateStatus.VALIDATING
    assert "数据库" in result.reason
