"""
RAG 文档知识库测试 ──────────────────────────────────────────────

覆盖设计文档 §17：
- Markdown 按标题分块（§17.2 第 1 条）
- 普通文本按段落 + Token 分块（§17.2 第 3 条）
- 保留标题、路径、行号、父级标题（§17.2）
- 引用字段完整（§17.4）
"""

from __future__ import annotations

from repoforge_core.documents import (
    ChunkingConfig,
    DocumentChunk,
    estimate_tokens,
    split_markdown,
    split_text,
)

# ═════════════════════════════════════════════════════════════════
# Markdown 分块（§17.2 第 1 条）
# ═════════════════════════════════════════════════════════════════


def test_split_markdown_by_headings() -> None:
    md = "# 标题A\n\n内容A\n\n## 标题B\n\n内容B\n"
    chunks = split_markdown(md, source="docs/a.md")
    # 两个标题 → 至少两块
    assert len(chunks) >= 2
    # 每块记录了父级标题
    headings = {c.parent_heading for c in chunks}
    assert "标题A" in headings or "标题B" in headings


def test_split_markdown_preserves_source_and_lines() -> None:
    md = "# H1\n\n正文第一行\n正文第二行\n"
    chunks = split_markdown(md, source="docs/guide.md")
    assert chunks
    assert chunks[0].source == "docs/guide.md"
    assert chunks[0].start_line == 1
    assert chunks[0].content_hash  # 内容哈希非空


def test_split_markdown_empty_returns_empty() -> None:
    assert split_markdown("") == []


# ═════════════════════════════════════════════════════════════════
# 普通文本分块（§17.2 第 3 条）
# ═════════════════════════════════════════════════════════════════


def test_split_text_by_paragraph() -> None:
    text = "第一段内容\n\n第二段内容\n\n第三段内容"
    chunks = split_text(text, source="doc.txt")
    assert len(chunks) >= 1
    # 每块内容非空
    assert all(c.text.strip() for c in chunks)


def test_split_text_oversized_is_broken_up() -> None:
    # 一个超长段落，超过 max_tokens
    long_text = "x" * 10000
    config = ChunkingConfig(target_tokens=50, max_tokens=100)
    chunks = split_text(long_text, config=config)
    # 应该被拆成多块
    assert len(chunks) > 1
    # 每块都不超过上限
    assert all(estimate_tokens(c.text) <= config.max_tokens for c in chunks)


# ═════════════════════════════════════════════════════════════════
# DocumentChunk 数据类（§17.4 引用字段）
# ═════════════════════════════════════════════════════════════════


def test_chunk_to_dict_has_citation_fields() -> None:
    chunk = DocumentChunk(
        text="内容",
        source="docs/auth.md",
        start_line=12,
        end_line=35,
        parent_heading="认证",
    )
    d = chunk.to_dict()
    # §17.4 要求的引用字段：文档名、路径、起止行号、摘要、哈希
    assert d["source"] == "docs/auth.md"
    assert d["start_line"] == 12
    assert d["end_line"] == 35
    assert d["content_hash"]
    assert d["text"] == "内容"


def test_chunk_content_hash_is_stable() -> None:
    c1 = DocumentChunk(text="相同内容")
    c2 = DocumentChunk(text="相同内容")
    assert c1.content_hash == c2.content_hash


def test_estimate_tokens_chinese() -> None:
    # 中文按 1.5 字符/token 估算
    assert estimate_tokens("中文内容测试") > 0
