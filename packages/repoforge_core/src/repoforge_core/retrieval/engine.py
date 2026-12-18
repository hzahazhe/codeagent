"""
混合检索引擎（Hybrid Retrieval Engine）─────────────────────────

RepoForge 的代码检索采用三路召回 + 融合排序:

1. Lexical（词汇匹配）: PostgreSQL 全文检索（tsvector / ts_rank）
2. Semantic（语义匹配）: pgvector 余弦相似度
3. Structural（结构匹配）: 符号表（函数名/类名）直接命中

为什么要三路？
- 全文检索擅长"字面出现"，比如搜 `AgentHarness` 能精确命中；
- 向量检索擅长"意思相近"，比如搜"怎么控制预算"能命中 budget 相关代码；
- 符号检索擅长"我要找定义"，比如搜 `execute` 能直接跳到函数定义。

融合策略: Weighted Reciprocal Rank Fusion (RRF)
    RRF(d) = Σ  weight_i / (k + rank_i(d))
- 用"排名"而不是"原始分数"融合，因为 ts_rank 和余弦距离量纲不同；
- k=60 是经验常数，作用是压低头部排名的绝对优势，让多路都命中的结果胜出。

本模块只做"检索"，不负责建索引（建索引见 indexing/indexer.py）。
"""

# 启用 PEP 563 延迟求值类型注解，降低运行期解析成本并支持前向引用
from __future__ import annotations

import json  # 用于解析 Symbol.span 中存储的起止行号 JSON 字符串
from contextlib import suppress  # 优雅静默指定异常的上下文管理器（此处用于重排器失败降级）
from dataclasses import dataclass, field  # 数据类工具，用于定义请求、命中项和追踪对象
from enum import StrEnum  # Python 3.11+ 字符串枚举，既具备枚举安全校验又能直接当 str 序列化
from typing import Any  # 兼容可选的异步数据库会话、嵌入模型、图检索器与重排器依赖
from uuid import UUID  # 仓库与版本快照的主键类型

from sqlalchemy import func, or_, select  # SQLAlchemy 查询构造器：SQL 函数、OR 条件与 SELECT 语句


class RecallSource(StrEnum):
    # 召回通道枚举：标明每条命中结果来自哪一路检索，用于权重映射与前端/评测归因
    LEXICAL = "lexical"  # PostgreSQL 全文检索（及 ILIKE 兜底）
    VECTOR = "vector"  # pgvector 向量语义相似度召回
    SYMBOL = "symbol"  # 符号表（类/函数名）结构化召回
    GRAPH = "graph"  # GraphRAG 图召回（实体/关系/社区摘要）


@dataclass  # 单条检索结果的统一数据结构（所有召回通道最终都归一化为 RetrievalHit 以便 RRF 融合）
class RetrievalHit:
    """单条检索结果"""

    text: str  # 命中的代码片段、符号签名或社区摘要文本
    file_path: str  # 所属文件相对路径（图召回时可能是 source_ref 或 "graph:community"）
    start_line: int = 1  # 命中片段起始行号（1-based）
    end_line: int = 10  # 命中片段结束行号（1-based）
    symbol_name: str | None = None  # 关联的符号名或图实体名（可选）
    symbol_kind: str | None = None  # 关联的符号种类或实体类型（可选）
    source: RecallSource = RecallSource.LEXICAL  # 最初命中该结果的召回通道
    score: float = 0.0  # 相关性分数（单路阶段为通道原始分，融合后会被 RRF 总分覆盖）
    chunk_id: str | None = None  # 对应 CodeChunk 的主键字符串（符号签名或图节点时为 None）
    revision_id: str | None = None  # 对应 RepositoryRevision 主键字符串，用于版本溯源

    def to_dict(self) -> dict[str, Any]:
        """序列化成可以放进事件/状态的小字典。"""
        # 仅保留关键定位信息与前 300 字预览，防止日志/可观测事件体积膨胀
        return {
            "file_path": self.file_path,  # 文件路径
            "start_line": self.start_line,  # 起始行
            "end_line": self.end_line,  # 结束行
            "symbol": self.symbol_name,  # 符号名
            "source": self.source.value,  # 召回来源字符串值
            "score": round(self.score, 5),  # 保留 5 位小数便于展示和对比
            "preview": self.text[:300],  # 截断预览，防止大段代码刷屏日志
        }


@dataclass  # 检索入参契约对象：把查询词、作用范围、过滤条件与预算打包在一起
class RetrievalRequest:
    """检索请求"""

    query: str  # 用户或 Agent 发起的自然语言 / 代码标识符查询
    repository_id: UUID  # 目标代码仓库 ID
    revision_id: UUID | None = None  # 可选：显式指定某个版本快照；None 时由引擎按策略查最新快照
    file_patterns: list[str] = field(default_factory=list)  # 按文件路径 glob 模式过滤（由 _filter_hits 生效执行）
    symbol_kinds: list[str] = field(default_factory=list)  # 按符号类型过滤，如 function/class/method（由 _filter_hits 生效执行）
    top_k: int = 10  # 最终最多返回的结果条数上限
    token_budget: int = 6000  # 最终返回结果的估算 Token 总预算上限（防止把 LLM 上下文撑爆）


@dataclass  # 白盒检索追踪对象：完整留存多路原始召回、RRF 融合与最终裁剪结果，是 RAG 评测与排错的核心依据
class RetrievalTrace:
    """检索追踪——记录每一步的召回结果，用于评测和调试"""

    query: str = ""  # 本次检索的原始查询串
    lexical_hits: list[RetrievalHit] = field(default_factory=list)  # 词汇路原始召回列表
    vector_hits: list[RetrievalHit] = field(default_factory=list)  # 向量路原始召回列表
    symbol_hits: list[RetrievalHit] = field(default_factory=list)  # 符号路原始召回列表
    graph_hits: list[RetrievalHit] = field(default_factory=list)  # GraphRAG 图路原始召回列表
    fused_hits: list[RetrievalHit] = field(default_factory=list)  # RRF 融合排序后的中间列表
    final_hits: list[RetrievalHit] = field(default_factory=list)  # 经去重、重排、扩展、预算裁剪后的最终结果

    def summary(self) -> dict[str, int]:
        # 生成各通道命中数量的精简摘要，便于快速定位"哪一路没召回"或"是否被预算截断"
        return {
            "lexical": len(self.lexical_hits),
            "vector": len(self.vector_hits),
            "symbol": len(self.symbol_hits),
            "graph": len(self.graph_hits),
            "final": len(self.final_hits),
        }


class HybridRetrievalEngine:
    """
    混合检索引擎——协调三种召回策略并融合排序。

    参数:
        session: SQLAlchemy AsyncSession（异步）。传 None 时所有召回返回空，
                 便于在没有数据库的单元测试里跑通流程。
        embedding_model: 可选，用于把 query 编码成向量。
                 没有它的时候跳过向量召回（不影响其它两路）。
        latest_revision_only: 未显式指定 revision 时，是否只搜最新 revision。
    """

    # RRF 平滑常数 k=60（来自 Cormack et al. 2009 原论文的经典推荐值）：
    # 防止单路第 1 名（1/(k+1)）绝对碾压多路都排在前列的候选，提升多源共识文档的排名
    RRF_K: int = 60

    # 各召回通道的先验权重（Weighted RRF）：支持后续通过 L2 自我进化系统基于基准评测调优
    ROUTE_WEIGHTS: dict[RecallSource, float] = {
        RecallSource.LEXICAL: 1.0,  # 精确词面匹配权重最高
        RecallSource.VECTOR: 1.0,  # 语义向量召回同等重要
        RecallSource.SYMBOL: 0.8,  # 符号名匹配略低权重，避免高频通用函数名（如 run/get）过度霸榜
        RecallSource.GRAPH: 0.9,  # GraphRAG 实体与社区摘要提供跨模块全局视角，权重居中偏高
    }

    def __init__(
        self,
        session: Any = None,  # 可选异步数据库会话
        embedding_model: Any = None,  # 可选向量嵌入模型
        latest_revision_only: bool = True,  # 默认只查仓库最新一次索引的 Revision，避免新旧版本重复命中
        graph_retriever: Any = None,  # 可选 GraphRAG 图检索器（依赖注入）
        reranker: Any = None,  # 可选二阶段交叉编码器/LLM 重排器（依赖注入）
    ) -> None:
        self._session = session  # 保存数据库会话
        self._embedding_model = embedding_model  # 保存嵌入模型
        self._latest_revision_only = latest_revision_only  # 保存版本过滤策略
        # GraphRAG 图检索器（可选）。注入后启用 graph 召回；未注入则跳过。
        self._graph_retriever = graph_retriever
        # 二阶段重排器（可选）。注入后在 RRF 融合去重后执行精细重排。
        self._reranker = reranker

    # ══════════════════════════════════════════════════════════
    # 主入口
    # ══════════════════════════════════════════════════════════

    async def search(
        self, request: RetrievalRequest, trace: RetrievalTrace | None = None
    ) -> list[RetrievalHit]:
        """执行混合检索: 三路召回 → RRF 融合 → 去重 → 上下文扩展 → Token 裁剪"""
        # 允许调用方传入外部 trace 对象以便观测内部各阶段明细；未传则内部创建
        if trace is None:
            trace = RetrievalTrace(query=request.query)

        # ── 阶段 1：四路召回（并发安全设计）────────────────────────
        # 关键并发工程细节（面试高频考点）：
        # SQLAlchemy 官方严禁在同一个 `AsyncSession` 实例上用 asyncio.gather 并发执行多条 SQL
        # （在真实 PostgreSQL + psycopg3 连接下会直接抛 `InvalidRequestError: concurrent operations are not permitted`）。
        # 因此：
        # 1) 共享同一个 self._session 的三路数据库查询（lexical / vector / symbol）串行执行，杜绝连接竞争崩溃；
        # 2) 纯内存的 AST GraphRAG 召回不触碰数据库，与上述 DB 路通过 asyncio.gather 并行执行以压低总延迟。
        import asyncio

        async def _run_db_routes() -> tuple[
            list[RetrievalHit], list[RetrievalHit], list[RetrievalHit]
        ]:
            """在同一 AsyncSession 上安全串行执行三路数据库召回。"""
            lexical = await self._lexical_search(request)  # 通道 1：PostgreSQL 全文检索（含 ILIKE 兜底）
            vector = await self._vector_search(request)  # 通道 2：pgvector 余弦相似度语义检索
            symbol = await self._symbol_search(request)  # 通道 3：AST/Tree-sitter 符号表与实现代码块检索
            return lexical, vector, symbol

        (
            (trace.lexical_hits, trace.vector_hits, trace.symbol_hits),
            trace.graph_hits,
        ) = await asyncio.gather(
            _run_db_routes(),  # 数据库三路（单 session 内串行，并发安全）
            self._graph_search(request),  # 通道 4：纯内存 GraphRAG 实体与社区摘要召回（与 DB 路并行）
        )

        # 阶段 2：使用加权 RRF 融合四路异构召回结果（消除不同打分体系的量纲差异）
        trace.fused_hits = self._rrf_fusion(
            trace.lexical_hits,
            trace.vector_hits,
            trace.symbol_hits,
            trace.graph_hits,
        )
        # 阶段 3：防御性去重 + 按 file_patterns / symbol_kinds 执行精确条件过滤
        fused = self._deduplicate(trace.fused_hits)
        fused = self._filter_hits(fused, request.file_patterns, request.symbol_kinds)
        # 阶段 4：可选二阶段精排（Recall + Rerank 两阶段经典检索架构）
        if self._reranker is not None and fused:
            with suppress(Exception):  # 重排失败优雅降级回 RRF 顺序（高可用保护，绝不让精排拖垮主链路）
                # 精排候选池取 top_k 的 2 倍（至少 10 条），在精排质量与延迟之间取得平衡
                fused = await self._reranker.rerank(
                    request.query, fused, top_k=max(request.top_k * 2, 10)
                )
        # 阶段 5：将每条命中的行号范围前后各外扩若干行，指引 Agent 后续读取更完整的上下文
        fused = self._expand_context(fused)
        # 阶段 6：按 Token 预算和 top_k 硬截断，确保最终喂给 LLM 的上下文紧凑且不超限
        trace.final_hits = self._trim_by_token_budget(fused, request.token_budget, request.top_k)
        return trace.final_hits

    # ══════════════════════════════════════════════════════════
    # 三路召回
    # ══════════════════════════════════════════════════════════

    async def _lexical_search(self, request: RetrievalRequest) -> list[RetrievalHit]:
        """
        PostgreSQL 全文检索。

        用 `to_tsvector('simple', text) @@ websearch_to_tsquery('simple', q)`
        而不是 ILIKE：
        - ILIKE 无法排序、也走不了索引；
        - 'simple' 配置不做词干化，对代码（标识符、下划线）更合适。

        如果查询词太"符号化"（比如 `a.b()`），FTS 可能召回 0 条，
        这时退化成 ILIKE 保证至少能搜到。
        """
        # 延迟导入 ORM 模型，减少模块初始化循环依赖与无数据库单测的导入负担
        from repoforge_core.repositories.domain.models import CodeChunk, RepositoryRevision

        # 无数据库会话或查询为空白时直接返回空列表
        if self._session is None or not request.query.strip():
            return []

        # 解析目标 Revision；返回 False 表示该仓库尚未完成过索引，无需再发无意义的 SQL
        revision_filter = await self._revision_filter(request, RepositoryRevision)
        if revision_filter is False:
            return []

        # 构造 PostgreSQL 全文检索表达式：
        # 必须用 literal_column("'simple'") 生成 SQL 字面量 'simple' 而非绑定参数 $1，
        # 否则 PostgreSQL 查询规划器无法命中表达式 GIN 索引 `ix_code_chunks_fts`（会退化为全表扫描）。
        from sqlalchemy import literal_column

        fts_config = literal_column("'simple'")
        # 使用 websearch_to_tsquery 安全解析用户输入（支持空格分词、引号短语、自动忽略非法符号不报错）
        tsquery = func.websearch_to_tsquery(fts_config, request.query)
        # 对代码块文本构造与 GIN 索引完全同构的 `to_tsvector('simple', text)` 表达式
        tsvector = func.to_tsvector(fts_config, CodeChunk.text)
        # 计算 PostgreSQL 全文匹配相关度得分 ts_rank
        rank = func.ts_rank(tsvector, tsquery)

        # 构造查询：使用 `@@` 全文匹配操作符过滤，按相关性降序取前 30 条作为粗排候选
        stmt = (
            select(CodeChunk, rank.label("score"))
            .where(tsvector.op("@@")(tsquery))
            .order_by(rank.desc())
            .limit(30)
        )
        rows = await self._fetch(stmt, revision_filter)
        # 关键兜底：当代码查询包含特殊符号导致 FTS 0 命中时，退化为 ILIKE 子串模糊匹配
        if not rows:
            rows = await self._lexical_fallback(request, revision_filter)

        # 将 ORM 查询结果映射为统一的 RetrievalHit 对象列表
        return [
            RetrievalHit(
                text=chunk.text,
                file_path=chunk.file_path,
                start_line=chunk.start_line,
                end_line=chunk.end_line,
                source=RecallSource.LEXICAL,
                score=float(score or 0.0),
                chunk_id=str(chunk.id),
                revision_id=str(chunk.revision_id),
            )
            for chunk, score in rows
        ]

    async def _lexical_fallback(
        self, request: RetrievalRequest, revision_filter: Any
    ) -> list[tuple[Any, float]]:
        """全文检索无结果时的兜底：模糊匹配。"""
        from repoforge_core.repositories.domain.models import CodeChunk

        # 构造不区分大小写的子串通配模式，截取前 200 字符防止超长模式拖慢匹配
        needle = f"%{request.query.strip()[:200]}%"
        # 按代码块长度升序排序取前 20 条（启发式：在同样命中的前提下，越短的块信噪比越高）
        stmt = (
            select(CodeChunk, func.coalesce(func.length(CodeChunk.text), 0).label("score"))
            .where(CodeChunk.text.ilike(needle))
            .order_by(func.length(CodeChunk.text).asc())
            .limit(20)
        )
        rows = await self._fetch(stmt, revision_filter)
        # 长文本靠后：短 chunk 通常更聚焦；统一赋予较低原始分 0.1（RRF 实际只看排序位置）
        return [(chunk, 0.1) for chunk, _ in rows]

    async def _vector_search(self, request: RetrievalRequest) -> list[RetrievalHit]:
        """
        pgvector 语义检索。

        需要 embedding_model 把 query 编码成向量。没有模型时直接返回空，
        这样在没配模型的环境里也能跑（只是少了语义召回这一路）。
        """
        from repoforge_core.repositories.domain.models import CodeChunk, RepositoryRevision

        # 无数据库或未注入 embedding 模型时静默跳过向量通道
        if self._session is None or self._embedding_model is None:
            return []

        try:
            # 将用户的自然语言查询实时编码为与入库时同维度的查询向量
            from repoforge_core.agents.model_provider import embed_one

            query_vec = await embed_one(self._embedding_model, request.query)
        except Exception:  # noqa: BLE001 - 嵌入失败不应该让整个检索挂掉
            # 容错降级：Embedding API 抖动时仅关闭语义路，其余词汇/符号/图路照常工作
            return []
        if not query_vec:
            return []

        # 解析待检索的 Revision 版本快照
        revision_filter = await self._revision_filter(request, RepositoryRevision)
        if revision_filter is False:
            return []

        # 使用 pgvector 提供的余弦距离运算符 `<=>`（cosine_distance ∈ [0, 2]，越小越相似）
        distance = CodeChunk.embedding.cosine_distance(query_vec)
        # 转换为余弦相似度 `1 - distance` 作为展示分数；只查已计算向量的行，按距离升序取 Top 30
        stmt = (
            select(CodeChunk, (1 - distance).label("score"))
            .where(CodeChunk.embedding.is_not(None))
            .order_by(distance.asc())
            .limit(30)
        )
        rows = await self._fetch(stmt, revision_filter)
        # 归一化为标准 RetrievalHit
        return [
            RetrievalHit(
                text=chunk.text,
                file_path=chunk.file_path,
                start_line=chunk.start_line,
                end_line=chunk.end_line,
                source=RecallSource.VECTOR,
                score=float(score or 0.0),
                chunk_id=str(chunk.id),
                revision_id=str(chunk.revision_id),
            )
            for chunk, score in rows
        ]

    async def _symbol_search(self, request: RetrievalRequest) -> list[RetrievalHit]:
        """
        符号检索：按名字找定义。

        两个用途：
        1. 用户问"X 函数在哪" —— 直接命中；
        2. 作为结构召回的补充 —— 拿到符号后把它的代码块也带回结果。
        """
        from repoforge_core.repositories.domain.models import (
            CodeChunk,
            RepositoryRevision,
            Symbol,
        )

        # 空会话或空查询直接返回
        if self._session is None or not request.query.strip():
            return []

        # 解析目标 Revision，未索引仓库直接短路返回
        revision_filter = await self._revision_filter(request, RepositoryRevision)
        if revision_filter is False:
            return []

        # 从查询里抽出可能的标识符（下划线/驼峰的 token），例如从中文问句里剥离出类名/函数名
        tokens = _identifier_tokens(request.query)
        if not tokens:
            return []

        # 只要符号名模糊匹配任意一个候选标识符即命中，最多取 20 个符号防爆炸
        conditions = [Symbol.name.ilike(f"%{tok}%") for tok in tokens]
        stmt = select(Symbol).where(or_(*conditions)).limit(20)
        symbols = await self._fetch_scalars(stmt, revision_filter, Symbol)

        # 消除 N+1 查询：用单条 `CodeChunk.symbol_id.in_(symbol_ids)` 批量拉回全部关联代码块，
        # 替代原先在 for 循环中最多发 20 次独立 SQL 的低效写法，并按 symbol_id 归组（每个符号最多保留 2 块）
        chunks_by_symbol: dict[Any, list[Any]] = {}
        symbol_ids = [s.id for s in symbols]
        if symbol_ids:
            batch_stmt = select(CodeChunk).where(
                CodeChunk.symbol_id.in_(symbol_ids),
                *self._revision_conditions(revision_filter, CodeChunk),
            )
            for chunk in await self._fetch_scalars(batch_stmt, None, CodeChunk):
                bucket = chunks_by_symbol.setdefault(chunk.symbol_id, [])
                if len(bucket) < 2:  # 每个符号最多附带 2 个实现块，防止超大类刷屏
                    bucket.append(chunk)

        hits: list[RetrievalHit] = []
        for symbol in symbols:
            # 解析 Symbol.span JSON 得到 (start_line, end_line)
            span = _parse_span(symbol.span)
            # 先提取当前 symbol 自身的 kind 字符串（修复原先误用 hits[0].symbol_kind 导致后续符号标签错贴的 Bug）
            sym_kind = symbol.kind.value if hasattr(symbol.kind, "value") else str(symbol.kind)
            # 符号本身的签名 + docstring 前 400 字作为一条"证据"（结构概览）
            hits.append(
                RetrievalHit(
                    text=(
                        f"{symbol.signature or symbol.name}\n{(symbol.docstring or '')[:400]}"
                    ).strip(),
                    file_path=symbol.file_path,
                    start_line=span[0],
                    end_line=span[1],
                    symbol_name=symbol.name,
                    symbol_kind=sym_kind,
                    source=RecallSource.SYMBOL,
                    score=1.0,
                )
            )
            # 从批量预取字典中直接 O(1) 取出该符号关联的代码实现块（零额外 SQL 查询）
            for chunk in chunks_by_symbol.get(symbol.id, ()):
                hits.append(
                    RetrievalHit(
                        text=chunk.text,
                        file_path=chunk.file_path,
                        start_line=chunk.start_line,
                        end_line=chunk.end_line,
                        symbol_name=symbol.name,
                        symbol_kind=sym_kind,  # 使用当前符号自己的类型，保证 symbol_kinds 过滤精确
                        source=RecallSource.SYMBOL,
                        score=0.9,  # 实现体分数略低于符号签名本身，自然排在签名之后
                        chunk_id=str(chunk.id),
                    )
                )
        return hits

    async def _graph_search(self, request: RetrievalRequest) -> list[RetrievalHit]:
        """
        GraphRAG 图召回（可选，需注入 graph_retriever）。

        当没有注入 graph_retriever 时返回空，不影响其它三路。
        图召回的结果被转成 RetrievalHit，参与统一的 RRF 融合。
        """
        # 未注入图检索器或查询为空时直接跳过
        if self._graph_retriever is None or not request.query.strip():
            return []

        # graph_retriever 是同步的纯逻辑（GraphRetriever），直接调用
        try:
            result = self._graph_retriever.retrieve(
                query=request.query,
                top_k=request.top_k,
            )
        except Exception:  # noqa: BLE001 - 图召回失败不影响整体检索
            return []

        hits: list[RetrievalHit] = []
        # 命中的实体 → 转成 RetrievalHit（携带描述、来源文件路径、实体类型及匹配得分）
        for gh in result.entities:
            hits.append(
                RetrievalHit(
                    text=(gh.entity.description or gh.entity.name),
                    file_path=gh.entity.source_ref or "graph",
                    symbol_name=gh.entity.name,
                    symbol_kind=gh.entity.entity_type,
                    source=RecallSource.GRAPH,
                    score=gh.score,
                )
            )

        # 社区摘要 → 作为独立的"全局图景"命中，分数略低于直接实体命中
        # 这样既能给 Agent 提供宏观模块视角，又不会在 RRF 中压过精准命中的局部实体
        for summary in result.community_summaries:
            hits.append(
                RetrievalHit(
                    text=summary,
                    file_path="graph:community",
                    source=RecallSource.GRAPH,
                    score=0.7,
                )
            )

        return hits

    # ══════════════════════════════════════════════════════════
    # 数据库辅助
    # ══════════════════════════════════════════════════════════

    async def _revision_filter(self, request: RetrievalRequest, revision_model: Any) -> Any:
        """
        决定要检索哪个 revision。

        返回:
            revision_id（UUID）      → 只搜这个 revision
            None                     → 不限制（模型里有 revision_id 时用不上）
            False                    → 该仓库还没索引，直接返回空
        """
        # 优先级 1：请求显式指定了某个历史或特定 revision_id，直接锁定它
        if request.revision_id is not None:
            return request.revision_id
        # 优先级 2：若关闭了"仅搜最新版"开关，则返回 None 表示跨版本全量检索
        if not self._latest_revision_only:
            return None

        # 优先级 3：查该仓库按创建时间倒序的最新一条 Revision 主键
        stmt = (
            select(revision_model.id)
            .where(revision_model.repository_id == request.repository_id)
            .order_by(revision_model.created_at.desc())
            .limit(1)
        )
        try:
            result = await self._session.execute(stmt)
            latest = result.scalar_one_or_none()
        except Exception:  # noqa: BLE001 - 表还没建好时不要让检索崩掉
            return False
        # 查不到任何 Revision 说明仓库未索引，返回哨兵值 False 触发上游快速短路
        return latest if latest is not None else False

    @staticmethod
    def _revision_conditions(revision_filter: Any, model: Any) -> list[Any]:
        # 将哨兵值/UUID 统一转为可解包传入 `.where(*conds)` 的过滤条件列表
        if revision_filter in (None, False):
            return []
        return [model.revision_id == revision_filter]

    async def _fetch(self, stmt: Any, revision_filter: Any) -> list[tuple[Any, Any]]:
        """执行查询并统一处理"revision 限制"与异常。"""
        # 从 SELECT 语句的第一列元数据反射出主表 ORM 模型类，自动追加 revision_id 过滤条件
        model = stmt.column_descriptions[0].get("entity")
        if revision_filter not in (None, False) and model is not None:
            stmt = stmt.where(model.revision_id == revision_filter)
        try:
            result = await self._session.execute(stmt)
            # 返回形如 [(CodeChunk, score), ...] 的元组列表
            return list(result.all())
        except Exception:  # noqa: BLE001
            # 数据库异常/方言不兼容（如单测使用 SQLite 不支持 pgvector/tsvector）时安全降级返回空
            return []

    async def _fetch_scalars(self, stmt: Any, revision_filter: Any, model: Any) -> list[Any]:
        # 执行单实体列查询（返回扁平 ORM 对象列表而非 Row 元组），并统一注入 revision 过滤与异常兜底
        if revision_filter not in (None, False):
            stmt = stmt.where(model.revision_id == revision_filter)
        try:
            result = await self._session.execute(stmt)
            return list(result.scalars().all())
        except Exception:  # noqa: BLE001
            return []

    # ══════════════════════════════════════════════════════════
    # 融合和排序
    # ══════════════════════════════════════════════════════════

    def _rrf_fusion(
        self,
        lexical: list[RetrievalHit],
        vector: list[RetrievalHit],
        symbol: list[RetrievalHit],
        graph: list[RetrievalHit] | None = None,
    ) -> list[RetrievalHit]:
        """RRF 多源融合: 按 (path, start, end) 去重，按 RRF 总分排序"""
        # 兼容旧调用方只传三路不传 graph 的场景
        graph = graph or []
        # scores 记录每个位置键累计的加权 RRF 总分；hits_map 保留该位置对应的代表 RetrievalHit
        scores: dict[tuple, float] = {}
        hits_map: dict[tuple, RetrievalHit] = {}

        # 依次遍历四路召回及其配置权重
        for route_hits, weight in [
            (lexical, self.ROUTE_WEIGHTS[RecallSource.LEXICAL]),
            (vector, self.ROUTE_WEIGHTS[RecallSource.VECTOR]),
            (symbol, self.ROUTE_WEIGHTS[RecallSource.SYMBOL]),
            (graph, self.ROUTE_WEIGHTS[RecallSource.GRAPH]),
        ]:
            # rank 从 1 开始计位次（1-based），核心公式：RRF_i = weight / (RRF_K + rank)
            for rank, hit in enumerate(route_hits, start=1):
                # 以代码物理坐标 (文件路径, 起始行, 结束行) 作为跨通道同一片段的对齐主键
                key = (hit.file_path, hit.start_line, hit.end_line)
                # 多路同时命中同一代码块时，各路贡献的倒数排名分直接累加，从而把共识结果推向最前
                scores[key] = scores.get(key, 0.0) + weight / (self.RRF_K + rank)
                # 首次遇到该坐标时记录代表对象（按 lexical -> vector -> symbol -> graph 优先级保留）
                if key not in hits_map:
                    hits_map[key] = hit

        # 按累计 RRF 总分从高到低排序所有候选坐标键
        ordered = sorted(scores, key=lambda k: scores[k], reverse=True)
        # 把融合分数写回 hit，方便前端/日志展示与后续评测分析
        for key in ordered:
            hits_map[key].score = scores[key]
        return [hits_map[k] for k in ordered]

    @staticmethod
    def _deduplicate(hits: list[RetrievalHit]) -> list[RetrievalHit]:
        """去重: 移除位置相同的 chunk"""
        # 保持原有排序稳定性（保序去重），以 (file_path, start_line, end_line) 判重
        seen: set[tuple] = set()
        result: list[RetrievalHit] = []
        for hit in hits:
            key = (hit.file_path, hit.start_line, hit.end_line)
            if key not in seen:
                seen.add(key)
                result.append(hit)
        return result

    @staticmethod
    def _filter_hits(
        hits: list[RetrievalHit],
        file_patterns: list[str],
        symbol_kinds: list[str],
    ) -> list[RetrievalHit]:
        """
        按请求声明的 `file_patterns`（glob 通配符，如 `["*.py", "app/services/*"]`）
        与 `symbol_kinds`（如 `["function", "class"]`）过滤融合后的候选命中。
        """
        if not file_patterns and not symbol_kinds:  # 未指定任何过滤条件时零开销原样返回
            return hits
        import fnmatch
        from pathlib import PurePosixPath

        allowed_kinds = {k.strip().lower() for k in symbol_kinds if k.strip()}
        filtered: list[RetrievalHit] = []
        for hit in hits:
            norm_path = hit.file_path.replace("\\", "/")  # 统一 POSIX 路径分隔符便于跨平台 glob 匹配
            if file_patterns:
                basename = PurePosixPath(norm_path).name  # 同时支持匹配文件名（如 "*.py"）与完整相对路径（如 "app/*.py"）
                if not any(
                    fnmatch.fnmatch(norm_path, pat) or fnmatch.fnmatch(basename, pat)
                    for pat in file_patterns
                ):
                    continue
            if allowed_kinds:
                hit_kind = (hit.symbol_kind or "").strip().lower()
                if hit_kind not in allowed_kinds:
                    continue
            filtered.append(hit)
        return filtered

    @staticmethod
    def _expand_context(hits: list[RetrievalHit], expand: int = 5) -> list[RetrievalHit]:
        """
        扩展上下文: 包含相邻行，让 Agent 看到完整函数。

        注意这里只调整"行号范围"，真正的文本由 Agent 用
        read_file(start_line, end_line) 再取——
        避免把大量代码塞进上下文。
        """
        for hit in hits:
            # 起始行向上扩展 expand 行，并钳制最小为 1（防止出现 0 或负数行号）
            hit.start_line = max(1, hit.start_line - expand)
            # 结束行向下扩展 expand 行（后续 read_file 会自然截断到文件真实末尾）
            hit.end_line = hit.end_line + expand
        return hits

    @staticmethod
    def _trim_by_token_budget(
        hits: list[RetrievalHit], budget: int, top_k: int
    ) -> list[RetrievalHit]:
        """Token 预算裁剪: 超过预算或数量上限即停止"""
        result: list[RetrievalHit] = []
        total = 0  # 已选入结果的累计估算 Token 数
        for hit in hits:
            # 达到条数上限 top_k 即停止收集
            if len(result) >= top_k:
                break
            # 按较保守的 3 字符/token 估算（比英文 4 字符更严格，兼顾代码符号与中英文注释，留出安全余量）
            est = len(hit.text) // 3
            # 关键细节 `and result`：保证即便第 1 条结果本身很长，也至少返回 1 条最高相关命中，不返回空集
            if total + est > budget and result:
                break
            result.append(hit)
            total += est
        return result


# ═════════════════════════════════════════════════════════════════
# 小工具
# ═════════════════════════════════════════════════════════════════

# 中英文常见疑问词与停用词表：避免这些高频词被当成代码标识符送入 Symbol.name ILIKE 查出无关函数
_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "how",
        "what",
        "why",
        "is",
        "are",
        "to",
        "of",
        "in",
        "and",
        "怎么",
        "如何",
        "为什么",
        "这个",
        "那个",
        "请",
        "帮我",
        "一下",
    }
)


def _identifier_tokens(query: str) -> list[str]:
    """
    从自然语言里抖出"像标识符"的词。

    例如 "AgentHarness 怎么控制预算" -> ["AgentHarness"]
    只保留含字母、长度>=3 的词，过滤停用词。
    """
    import re  # 局部导入正则模块

    tokens: list[str] = []
    # 按非 ASCII 标识符字符（空格、中文、括号、标点等）切分查询串
    for raw in re.split(r"[^A-Za-z0-9_.]+", query):
        # 剥掉首尾可能残留的点号或下划线
        token = raw.strip("._")
        # 过滤过短片段（如 `a`、`id`、`db`），避免 ILIKE '%id%' 命中半个代码库
        if len(token) < 3:
            continue
        # 过滤英文常见停用词
        if token.lower() in _STOPWORDS:
            continue
        # 过滤纯数字/版本号（如 `2026`、`1.0.0`），确保至少包含一个英文字母
        if not any(ch.isalpha() for ch in token):
            continue
        tokens.append(token)
    # 最多取前 5 个候选标识符，限制 SQL 中 OR 条件个数，保护数据库查询性能
    return tokens[:5]


def _parse_span(span: str | None) -> tuple[int, int]:
    """解析 Symbol.span（JSON 文本）成 (start_line, end_line)。"""
    # 缺省值兜底：无 span 时返回 (1, 1)
    if not span:
        return (1, 1)
    try:
        # 反序列化 JSON，预期形如 `{"start_line": 10, "end_line": 25}`
        data = json.loads(span)
    except (json.JSONDecodeError, TypeError):
        # 数据损坏或类型异常时安全降级，不阻断检索主流程
        return (1, 1)
    # 提取起始行号并确保非空正整数（空或 0 回退为 1）
    start = int(data.get("start_line", 1) or 1)
    # 提取结束行号（缺失时回退为 start）
    end = int(data.get("end_line", start) or start)
    # 用 max(start, end) 保证区间合法（end_line 永远不会小于 start_line）
    return (start, max(start, end))
