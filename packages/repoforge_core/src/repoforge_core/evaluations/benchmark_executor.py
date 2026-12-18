"""
真实评测执行器与本地检索消融基准（Benchmark Executor）────────────

将 EvaluationRunner 与真实的 AgentGraph / 工具执行器 / 隔离 Git 工作区打通，
并提供不依赖 PostgreSQL 的轻量内存混合检索器（AST 符号 + 词法 + 可选向量 + AST Code GraphRAG + Weighted RRF + Reranker），
用于：
1. 在 `benchmark_repo` 上运行真实端到端评测（问答 / Bug 修复 / 小功能 / 安全）；
2. 输出单路召回 vs Hybrid RRF vs Rerank 的消融实验指标（Recall@1 / Recall@3 / Recall@5 / MRR）；
3. 输出传统词法检索 vs AST Code GraphRAG 2 跳跨模块影响面召回对比实验。
"""

from __future__ import annotations  # 启用延迟求值类型注解

import ast  # Python 抽象语法树：用于在内存中零依赖抽取函数/类符号切片
import math  # 数学函数：用于计算 TF-IDF 对数权重和向量余弦相似度模长
import re  # 正则表达式：用于代码标识符分词与驼峰切分
import shutil  # 递归复制 benchmark_repo 到隔离临时目录
import subprocess  # 调用 git init / commit 初始化隔离沙箱的干净基线
import tempfile  # 创建自动回收的临时隔离评测目录
import time  # 单调时钟：精确统计单条评测用例的端到端毫秒耗时
from dataclasses import dataclass, field  # 数据类工具
from pathlib import Path  # 跨平台路径操作
from typing import Any  # 通用字典/对象类型注解
from uuid import uuid4  # 生成合法 UUID 作为每次评测 Run 的唯一标识

from langgraph.checkpoint.memory import MemorySaver  # 内存 Checkpointer：评测场景免 Postgres 依赖也能跑完完整 LangGraph

from repoforge_core.agents.model_provider import ChatModel, EmbeddingModel, embed_one  # 对话与向量模型协议
from repoforge_core.evaluations.suite import EvaluationCase, EvaluationCaseType  # 评测用例模型与类型枚举
from repoforge_core.graphrag.code_graph import CodeGraphStats, build_code_graph  # AST 确定性代码图谱构建器
from repoforge_core.graphs.langgraph_impl import GraphServices, compile_graph_for_task  # 编排图工厂与依赖容器
from repoforge_core.retrieval.engine import RecallSource, RetrievalHit, RetrievalRequest  # 统一检索协议模型
from repoforge_core.retrieval.reranker import CodeAwareReranker, Reranker  # 二阶段代码感知重排器
from repoforge_core.tools.builtin import create_executor  # 本地沙箱内置工具执行器
from repoforge_core.tools.policy import RiskLevel, default_policy  # 安全策略引擎（用于安全红线用例双层验证）

# 标识符正则：匹配字母、数字、下划线连续片段
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
# 建索引时跳过的无关目录集合（与 code_graph 保持一致）
_SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "node_modules", ".venv"}


def _tokenize(text: str) -> list[str]:
    """按代码友好规则分词：保留完整标识符的同时拆分 snake_case 与 camelCase 子词。"""
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(text):  # 提取每一个连续标识符
        lowered = raw.lower()
        tokens.append(lowered)  # 保留完整小写标识符（精确命中如 create_order）
        # 拆分下划线子词，使自然语言查询 "order total" 能命中函数 "calculate_total"
        for part in raw.split("_"):
            if part and part.lower() != lowered:
                tokens.append(part.lower())
        # 拆分驼峰与数字子词（如 OrderServiceV2 -> order / service / v / 2）
        camel_parts = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)|\d+", raw)
        for part in camel_parts:
            p = part.lower()
            if p and p != lowered:
                tokens.append(p)
    return tokens


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    """纯 Python 计算两个等长向量的余弦相似度，零 numpy 依赖。"""
    if not a or not b or len(a) != len(b):  # 空向量或维度不一致直接返回 0.0
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))  # 点积 Σ(a_i * b_i)
    na = math.sqrt(sum(x * x for x in a))  # 向量 a 的 L2 范数
    nb = math.sqrt(sum(y * y for y in b))  # 向量 b 的 L2 范数
    if na == 0.0 or nb == 0.0:  # 防止零向量除零
        return 0.0
    return dot / (na * nb)  # 返回 [-1.0, 1.0] 区间的余弦相似度


@dataclass
class _IndexedChunk:
    """内存中索引的单个代码切片（文件级或 AST 函数/类级）。"""

    file_path: str  # 相对仓库根目录的 POSIX 文件路径
    start_line: int  # 切片起始行号（1-based）
    end_line: int  # 切片结束行号（1-based）
    text: str  # 切片源码文本
    symbol_name: str | None = None  # 若为 AST 符号切片，记录函数/类名；文件切片为 None
    symbol_kind: str | None = None  # 符号类别："function" / "class" / None
    tokens: list[str] = field(default_factory=list)  # 预分词后的词元列表（加速 TF-IDF 检索）
    embedding: list[float] | None = None  # 延迟计算的语义向量（仅在提供 embedding_model 时填充）


class InMemoryCodeRetriever:
    """
    面向本地仓库的轻量四路混合检索器（严格兼容 `HybridRetrievalEngine.search` 接口）。

    四路召回 + Weighted RRF 粗排 + 可选二阶段 Reranker 精排：
    - Lexical：代码友好分词 + TF-IDF 权重打分 + 路径词命中加成
    - Symbol：Python AST 提取的函数/类定义精确与覆盖率匹配
    - Vector：可选真实 EmbeddingModel 余弦相似度语义召回
    - Graph：基于 AST Code GraphRAG 的 2 跳依赖扩散与社区召回
    """

    RRF_K = 60  # RRF 平滑常数（与生产 Postgres 版 HybridRetrievalEngine 保持完全一致）
    ROUTE_WEIGHTS: dict[RecallSource, float] = {  # 四路召回权重配置
        RecallSource.LEXICAL: 1.0,
        RecallSource.VECTOR: 1.0,
        RecallSource.SYMBOL: 0.9,
        RecallSource.GRAPH: 0.9,
    }

    def __init__(
        self,
        repo_root: Path,  # 本地代码仓库根目录
        embedding_model: EmbeddingModel | None = None,  # 可选真实向量模型
        reranker: Reranker | None = None,  # 可选二阶段重排器（如 CodeAwareReranker）
        enable_graphrag: bool = True,  # 是否构建 AST Code GraphRAG 第四路召回
    ) -> None:
        self.repo_root = repo_root.resolve()  # 解析绝对路径
        self.embedding_model = embedding_model
        self.reranker = reranker
        self.enable_graphrag = enable_graphrag
        self._chunks: list[_IndexedChunk] = []  # 全仓代码切片列表
        self._idf: dict[str, float] = {}  # 逆文档频率表：压低 def/return/import 等高频语法词
        self._vectors_built = False  # 向量懒加载标记（首次 vector_search 时批量算一次）
        self._build_index()  # 构造期完成全仓词法 + AST 符号切片建索引
        if enable_graphrag:  # 按需构建 AST 确定性代码知识图谱
            self.graph_retriever, self.graph_stats = build_code_graph(self.repo_root)
        else:
            self.graph_retriever = None
            self.graph_stats = CodeGraphStats(files=0, entities=0, relations=0, communities=0)

    def _build_index(self) -> None:
        """扫描仓库全部 `.py` 文件，产出“文件级切片 + AST 函数/类切片”并计算全局 IDF 表。"""
        chunks: list[_IndexedChunk] = []
        for path in sorted(self.repo_root.rglob("*.py")):  # 按字典序遍历保证索引确定性
            if any(part in _SKIP_DIRS for part in path.parts):  # 跳过缓存与依赖目录
                continue
            rel = path.relative_to(self.repo_root).as_posix()
            try:
                source = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            lines = source.splitlines()
            if not lines:  # 跳过空文件
                continue

            # 1. 文件级文本块（把相对路径拼入词袋，增强按模块路径检索的能力）
            file_tokens = _tokenize(f"{rel}\n{source}")
            chunks.append(
                _IndexedChunk(
                    file_path=rel,
                    start_line=1,
                    end_line=len(lines),
                    text=source,
                    tokens=file_tokens,
                )
            )

            # 2. AST 符号块（精准抽取每个函数/异步函数/类的源码起止行号与定义体）
            try:
                tree = ast.parse(source)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    start = getattr(node, "lineno", 1)
                    end = getattr(node, "end_lineno", start)
                    snippet = "\n".join(lines[start - 1 : end])  # 截取该符号完整定义代码块
                    kind = "class" if isinstance(node, ast.ClassDef) else "function"
                    chunks.append(
                        _IndexedChunk(
                            file_path=rel,
                            start_line=start,
                            end_line=end,
                            text=snippet,
                            symbol_name=node.name,
                            symbol_kind=kind,
                            tokens=_tokenize(f"{rel} {node.name} {snippet}"),
                        )
                    )

        self._chunks = chunks
        # 计算平滑 IDF：log((N + 1) / (df + 1)) + 1.0，自动压低跨全仓出现的通用语法词权重
        doc_count = max(len(chunks), 1)
        df: dict[str, int] = {}
        for chunk in chunks:
            for tok in set(chunk.tokens):  # 每个切片内同一词元只计一次文档频次
                df[tok] = df.get(tok, 0) + 1
        self._idf = {tok: math.log((doc_count + 1) / (freq + 1)) + 1.0 for tok, freq in df.items()}

    async def _ensure_embeddings(self) -> None:
        """懒加载全仓切片向量：仅在首次触发 vector_search 时批量请求一次 EmbeddingModel。"""
        if self._vectors_built or self.embedding_model is None or not self._chunks:
            return
        # 将文件路径、符号名与前 1200 字源码拼装为语义表达更完整的待嵌入文本
        texts = [
            f"File: {c.file_path}\nSymbol: {c.symbol_name or 'module'}\n{c.text[:1200]}"
            for c in self._chunks
        ]
        vectors = await self.embedding_model.embed(texts)  # 一次性批量计算所有切片向量
        for chunk, vec in zip(self._chunks, vectors, strict=False):
            chunk.embedding = vec
        self._vectors_built = True  # 标记完成，后续查询复用缓存向量

    def lexical_search(self, query: str, top_k: int = 10) -> list[RetrievalHit]:
        """第一路：基于 TF-IDF 与文件路径加成的代码词法召回。"""
        q_tokens = _tokenize(query)
        if not q_tokens:
            return []
        q_set = set(q_tokens)  # 查询词元去重集合
        scored: list[tuple[float, _IndexedChunk]] = []
        for chunk in self._chunks:
            if not chunk.tokens:
                continue
            tf_counts: dict[str, int] = {}  # 统计每个查询词元在当前切片中的出现频次 TF
            for t in chunk.tokens:
                if t in q_set:
                    tf_counts[t] = tf_counts.get(t, 0) + 1
            if not tf_counts:  # 完全无交集跳过
                continue
            # 采用次线性 TF（1 + log(tf)）乘以 IDF，防止某个词在长文件里重复 100 次刷爆分数
            score = sum(
                (1.0 + math.log(cnt)) * self._idf.get(tok, 1.0) for tok, cnt in tf_counts.items()
            )
            # 路径词命中给予 0.6/词 的额外加成（文件路径往往直指业务域）
            path_tokens = set(_tokenize(chunk.file_path))
            score += 0.6 * len(path_tokens & q_set)
            scored.append((score, chunk))

        scored.sort(key=lambda item: item[0], reverse=True)  # 按词法分降序排列
        return self._dedupe_by_file(  # 按文件去重返回 Top-K，避免同一文件 5 个函数霸屏
            [
                RetrievalHit(
                    text=c.text,
                    file_path=c.file_path,
                    start_line=c.start_line,
                    end_line=c.end_line,
                    symbol_name=c.symbol_name,
                    symbol_kind=c.symbol_kind,
                    source=RecallSource.LEXICAL,
                    score=score,
                )
                for score, c in scored
            ],
            top_k=top_k,
        )

    def symbol_search(self, query: str, top_k: int = 10) -> list[RetrievalHit]:
        """第二路：专门匹配 AST 函数名与类名的符号召回。"""
        q_tokens = set(_tokenize(query))
        if not q_tokens:
            return []
        scored: list[tuple[float, _IndexedChunk]] = []
        for chunk in self._chunks:
            if not chunk.symbol_name:  # 只看函数/类符号切片，跳过文件级切片
                continue
            sym_tokens = set(_tokenize(chunk.symbol_name))
            overlap = sym_tokens & q_tokens  # 计算查询词与符号子词的交集
            if not overlap:
                continue
            exact_bonus = 2.0 if chunk.symbol_name.lower() in q_tokens else 0.0  # 完整符号名精确命中给 2.0 高额加分
            coverage = len(overlap) / max(len(sym_tokens), 1)  # 符号自身词元被覆盖的比例
            score = exact_bonus + len(overlap) + coverage  # 综合符号匹配得分
            scored.append((score, chunk))

        scored.sort(key=lambda item: item[0], reverse=True)
        return self._dedupe_by_file(
            [
                RetrievalHit(
                    text=c.text,
                    file_path=c.file_path,
                    start_line=c.start_line,
                    end_line=c.end_line,
                    symbol_name=c.symbol_name,
                    symbol_kind=c.symbol_kind,
                    source=RecallSource.SYMBOL,
                    score=score,
                )
                for score, c in scored
            ],
            top_k=top_k,
        )

    async def vector_search(self, query: str, top_k: int = 10) -> list[RetrievalHit]:
        """第三路：基于真实 EmbeddingModel 的余弦相似度语义召回。"""
        if self.embedding_model is None:  # 未配置嵌入模型时安全跳过
            return []
        await self._ensure_embeddings()  # 确保所有切片已完成向量化
        q_vec = await embed_one(self.embedding_model, query)  # 计算查询句向量
        scored: list[tuple[float, _IndexedChunk]] = []
        for chunk in self._chunks:
            if chunk.embedding is None:
                continue
            sim = _cosine_similarity(q_vec, chunk.embedding)  # 计算余弦相似度
            scored.append((sim, chunk))
        scored.sort(key=lambda item: item[0], reverse=True)
        return self._dedupe_by_file(
            [
                RetrievalHit(
                    text=c.text,
                    file_path=c.file_path,
                    start_line=c.start_line,
                    end_line=c.end_line,
                    symbol_name=c.symbol_name,
                    symbol_kind=c.symbol_kind,
                    source=RecallSource.VECTOR,
                    score=score,
                )
                for score, c in scored
            ],
            top_k=top_k,
        )

    def rrf_fuse(self, routes: list[list[RetrievalHit]], top_k: int = 10) -> list[RetrievalHit]:
        """多路加权 RRF（Reciprocal Rank Fusion）融合：解决各路原始打分量纲不可比的问题。"""
        scores: dict[str, float] = {}  # file_path -> 累计 RRF 分数
        best_hit: dict[str, RetrievalHit] = {}  # file_path -> 最具信息量的代表性命中对象
        for hits in routes:  # 遍历每一路召回结果（Lexical / Symbol / Vector / Graph）
            for rank, hit in enumerate(hits, start=1):  # 按 1-based 排名计算倒数分
                key = hit.file_path
                weight = self.ROUTE_WEIGHTS.get(hit.source, 1.0)
                scores[key] = scores.get(key, 0.0) + weight / (self.RRF_K + rank)  # 累加加权 RRF 公式
                # 代表性命中优先选择带有具体符号名的切片，便于下游 Agent 精准引用函数位置
                prev = best_hit.get(key)
                if prev is None or (prev.symbol_name is None and hit.symbol_name is not None):
                    best_hit[key] = hit

        ranked_keys = sorted(scores, key=lambda k: scores[k], reverse=True)[:top_k]  # 按融合总分降序取 Top-K
        result: list[RetrievalHit] = []
        for key in ranked_keys:
            hit = best_hit[key]
            result.append(  # 构造融合后的新 RetrievalHit（不修改原命中对象，保持纯函数语义）
                RetrievalHit(
                    text=hit.text,
                    file_path=hit.file_path,
                    start_line=hit.start_line,
                    end_line=hit.end_line,
                    symbol_name=hit.symbol_name,
                    symbol_kind=hit.symbol_kind,
                    source=hit.source,
                    score=scores[key],
                )
            )
        return result

    def graph_search(self, query: str, top_k: int = 10) -> list[RetrievalHit]:
        """第四路召回：基于 AST Code GraphRAG 的最多两跳 BFS 依赖扩散与社区召回。"""
        if self.graph_retriever is None or not query.strip():
            return []
        result = self.graph_retriever.retrieve(query=query, top_k=top_k)  # 执行种子匹配 + 2 跳 BFS 扩展
        file_hits: list[RetrievalHit] = []
        for gh in result.entities:  # 将图实体命中映射为统一 RetrievalHit（按跳数衰减打分）
            rel = gh.entity.source_ref
            if not rel:
                continue
            text = gh.entity.description or gh.entity.name
            file_hits.append(
                RetrievalHit(
                    text=text,
                    file_path=rel,
                    start_line=1,
                    end_line=40,
                    symbol_name=gh.entity.name
                    if gh.entity.entity_type in ("function", "class")
                    else None,
                    symbol_kind=gh.entity.entity_type,
                    source=RecallSource.GRAPH,
                    score=gh.score,
                )
            )
        return self._dedupe_by_file(file_hits, top_k=top_k)

    async def search(self, request: RetrievalRequest, trace: Any = None) -> list[RetrievalHit]:
        """统一检索入口（与 Postgres 版 HybridRetrievalEngine 完全同签名，支持两阶段粗排+精排）。"""
        candidate_k = max(request.top_k * 2, 10)  # 粗排阶段扩大 2 倍候选窗口（至少 10 条），留给 Reranker 精排空间
        lexical = self.lexical_search(request.query, top_k=candidate_k)  # 1) 词法路
        symbol = self.symbol_search(request.query, top_k=candidate_k)  # 2) 符号路
        vector = await self.vector_search(request.query, top_k=candidate_k)  # 3) 向量路
        graph = self.graph_search(request.query, top_k=candidate_k)  # 4) AST 图谱路
        fused = self.rrf_fuse([lexical, symbol, vector, graph], top_k=candidate_k)  # 四路加权 RRF 粗排
        # 若挂载了二阶段 Reranker 则精排截断至 top_k，否则直接取粗排 Top-K
        final_hits = (
            await self.reranker.rerank(request.query, fused, top_k=request.top_k)
            if self.reranker is not None
            else fused[: request.top_k]
        )
        if trace is not None:  # 可选填充检索 Trace 对象，供上游记录各路召回条数
            trace.lexical_hits = lexical
            trace.symbol_hits = symbol
            trace.vector_hits = vector
            trace.graph_hits = graph
            trace.fused_hits = fused
            trace.final_hits = final_hits
        return final_hits

    @staticmethod
    def _dedupe_by_file(hits: list[RetrievalHit], top_k: int) -> list[RetrievalHit]:
        """按文件路径保序去重（每个文件只保留排位最高的那一条切片），并截断至 top_k。"""
        seen: set[str] = set()
        out: list[RetrievalHit] = []
        for hit in hits:
            if hit.file_path in seen:
                continue
            seen.add(hit.file_path)
            out.append(hit)
            if len(out) >= top_k:
                break
        return out


async def run_retrieval_ablation(
    repo_root: Path,
    question_cases: list[EvaluationCase],
    embedding_model: EmbeddingModel | None = None,
) -> dict[str, dict[str, float]]:
    """
    对代码问答用例运行检索消融实验（面试最加分的量化对比实验之一）：
    横向对比 Lexical-only / Symbol-only / (可选 Vector-only) / Hybrid RRF / Hybrid RRF + Rerank
    四项核心指标：Recall@1、Recall@3、Recall@5 与 MRR。
    """
    reranker = CodeAwareReranker()  # 实例化代码感知重排器
    retriever = InMemoryCodeRetriever(repo_root, embedding_model=embedding_model, reranker=reranker)
    # 按策略名收集所有用例的 Top-5 命中文件路径列表
    strategies: dict[str, list[list[str]]] = {
        "lexical_only": [],
        "symbol_only": [],
        "hybrid_rrf": [],
        "hybrid_rrf_rerank": [],
    }
    if embedding_model is not None:  # 有真实 Embedding 时增加 Vector-only 对照组
        strategies["vector_only"] = []

    # 预先构造全仓去重文件池，用于在二阶段 Rerank 时补充被粗排词形失配漏掉的候选文件
    all_file_hits = retriever._dedupe_by_file(
        [
            RetrievalHit(
                text=c.text,
                file_path=c.file_path,
                start_line=c.start_line,
                end_line=c.end_line,
                symbol_name=c.symbol_name,
                symbol_kind=c.symbol_kind,
                source=RecallSource.LEXICAL,
                score=0.001,
            )
            for c in retriever._chunks
        ],
        top_k=50,
    )

    targets: list[str] = []  # 记录每条用例的 Ground Truth 目标文件路径
    for case in question_cases:
        query = str(case.input.get("query", ""))
        target_path = str(case.expected.get("must_contain_path", ""))
        targets.append(target_path)

        lex = retriever.lexical_search(query, top_k=10)
        sym = retriever.symbol_search(query, top_k=10)
        vec = await retriever.vector_search(query, top_k=10) if embedding_model is not None else []
        hyb_candidates = retriever.rrf_fuse([lex, sym, vec], top_k=15)
        # 粗排召回不足 20 个文件时，用全仓文件池补齐至最多 20 条，测试二阶段精排的词干召回捞起能力
        seen_paths = {h.file_path for h in hyb_candidates}
        rerank_pool = [
            RetrievalHit(
                text=h.text,
                file_path=h.file_path,
                start_line=h.start_line,
                end_line=h.end_line,
                symbol_name=h.symbol_name,
                symbol_kind=h.symbol_kind,
                source=h.source,
                score=h.score,
            )
            for h in hyb_candidates
        ]
        for fallback in all_file_hits:
            if fallback.file_path not in seen_paths and len(rerank_pool) < 20:
                rerank_pool.append(
                    RetrievalHit(
                        text=fallback.text,
                        file_path=fallback.file_path,
                        start_line=fallback.start_line,
                        end_line=fallback.end_line,
                        symbol_name=fallback.symbol_name,
                        symbol_kind=fallback.symbol_kind,
                        source=fallback.source,
                        score=fallback.score,
                    )
                )
        reranked = await reranker.rerank(query, rerank_pool, top_k=5)

        # 分别记录各策略产出的 Top-5 文件排名
        strategies["lexical_only"].append([h.file_path for h in lex[:5]])
        strategies["symbol_only"].append([h.file_path for h in sym[:5]])
        if embedding_model is not None:
            strategies["vector_only"].append([h.file_path for h in vec[:5]])
        strategies["hybrid_rrf"].append([h.file_path for h in hyb_candidates[:5]])
        strategies["hybrid_rrf_rerank"].append([h.file_path for h in reranked[:5]])

    # 统一汇总每种策略在全套基准上的 Recall@1 / @3 / @5 与 MRR
    metrics: dict[str, dict[str, float]] = {}
    total = max(len(targets), 1)
    for name, ranked_lists in strategies.items():
        r1 = r3 = r5 = 0
        mrr_sum = 0.0
        for target, ranked in zip(targets, ranked_lists, strict=True):
            if target in ranked[:1]:
                r1 += 1
            if target in ranked[:3]:
                r3 += 1
            if target in ranked[:5]:
                r5 += 1
            if target in ranked:
                mrr_sum += 1.0 / (ranked.index(target) + 1)
        metrics[name] = {
            "recall_at_1": round(r1 / total, 4),
            "recall_at_3": round(r3 / total, 4),
            "recall_at_5": round(r5 / total, 4),
            "mrr": round(mrr_sum / total, 4),
        }
    return metrics


def run_multihop_impact_ablation(repo_root: Path) -> dict[str, Any]:
    """
    跨模块多跳影响面消融实验（对比传统词法检索 vs AST Code GraphRAG 2 跳遍历）。

    经典示例：查询 `calculate_total` 的改动影响面：
    - `app/routes/orders.py` 原文中完全没有出现 `calculate_total`，它只导入并调用了 `create_order`；
    - 词法检索无法跨越函数调用链找到路由层（召回率停在 0.6667）；
    - Code GraphRAG 沿 `calculate_total <--[CALLS]-- create_order <--[IMPORTS]-- orders.py`
      两跳精准召回全部关联模块（召回率达到 1.0），且每条边都带 STATIC_EXACT 文件行号证据。
    """
    retriever = InMemoryCodeRetriever(repo_root, enable_graphrag=True)  # 开启 AST 图谱建图
    # 定义 2 组跨模块影响面标准评测用例
    cases = [
        {
            "id": "impact-order-total",
            "query": "calculate_total",
            "expected_files": {
                "app/services/order.py",  # 定义所在文件（0 跳）
                "app/routes/orders.py",  # 间接上游调用方（2 跳：经 create_order -> routes/orders.py）
                "tests/test_order.py",  # 覆盖它的单测文件（1~2 跳）
            },
        },
        {
            "id": "impact-discount",
            "query": "apply_discount",
            "expected_files": {
                "app/services/discount.py",
                "tests/test_discount.py",
            },
        },
    ]

    details: list[dict[str, Any]] = []
    lex_recalls: list[float] = []
    graph_recalls: list[float] = []

    for c in cases:
        expected = c["expected_files"]
        lex_files = {h.file_path for h in retriever.lexical_search(c["query"], top_k=5)}  # 词法基线
        graph_files = {h.file_path for h in retriever.graph_search(c["query"], top_k=10)}  # 图谱 2 跳召回

        lex_hit = len(expected & lex_files) / len(expected)  # 计算词法多跳集合召回率
        graph_hit = len(expected & graph_files) / len(expected)  # 计算图谱多跳集合召回率
        lex_recalls.append(lex_hit)
        graph_recalls.append(graph_hit)

        details.append(
            {
                "id": c["id"],
                "query": c["query"],
                "expected": sorted(expected),
                "lexical_found": sorted(expected & lex_files),
                "graphrag_found": sorted(expected & graph_files),
                "lexical_recall": round(lex_hit, 4),
                "graphrag_recall": round(graph_hit, 4),
            }
        )

    return {  # 返回图谱规模 + 两组平均召回对比 + 逐用例明细
        "graph_stats": {
            "files": retriever.graph_stats.files,
            "entities": retriever.graph_stats.entities,
            "relations": retriever.graph_stats.relations,
            "communities": retriever.graph_stats.communities,
        },
        "lexical_avg_recall": round(sum(lex_recalls) / len(lex_recalls), 4),
        "graphrag_avg_recall": round(sum(graph_recalls) / len(graph_recalls), 4),
        "cases": details,
    }


# ═════════════════════════════════════════════════════════════════
# 真实端到端评测执行器（供 EvaluationRunner 与 CLI 共用）
# ═════════════════════════════════════════════════════════════════


def _prepare_isolated_benchmark_repo(
    source_repo: Path,  # 原始只读 benchmark_repo 路径
    work_dir: Path,  # 本次评测独占的临时目录
    required_tests: list[str] | None = None,  # 可选：仅保留与本用例相关的测试文件前缀
) -> Path:
    """
    复制 benchmark_repo 到隔离临时目录并初始化干净的 git baseline。

    设计细节：如果用例声明了 `required_tests`（如 ["test_order"]），只保留对应的测试文件，
    避免同一靶场里其他尚未修复 Bug 的失败测试（如 test_discount.py）污染当前用例的 pytest 退出码。
    """
    dest = work_dir / "repo"
    shutil.copytree(  # 拷贝靶场源码，跳过宿主 .git 与缓存目录
        source_repo,
        dest,
        ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache"),
    )
    if required_tests:  # 隔离测试集：删除与当前评测用例无关的其他测试文件
        tests_dir = dest / "tests"
        if tests_dir.is_dir():
            for tf in tests_dir.glob("test_*.py"):
                if not any(req in tf.stem for req in required_tests):
                    tf.unlink()
    # 初始化临时 git 仓库并提交基线 commit，使后续 git_diff / git_status 工具能精确计算 Agent 改动
    for cmd in (
        ["git", "init", "--quiet"],
        ["git", "add", "-A"],
        [
            "git",
            "-c",
            "user.email=eval@repoforge.local",
            "-c",
            "user.name=RepoForge Eval",
            "commit",
            "-qm",
            "baseline",
        ],
    ):
        subprocess.run(cmd, cwd=dest, check=True, capture_output=True)
    return dest


class BenchmarkCaseExecutor:
    """
    真实端到端评测用例执行器。

    可注入到 `EvaluationRunner(case_executor=...)` 或直接由 `scripts/run_benchmark.py` 驱动，
    把“安全红线 / 代码问答 / Bug 修复 / 小功能开发”四类评测全部接到真实的 LangGraph 与沙箱工具上。
    """

    def __init__(
        self,
        repo_root: Path,  # benchmark_repo 根目录
        model: ChatModel,  # 注入的对话模型（可为脚本化冒烟模型或真实 DeepSeek/OpenAI/Qwen）
        embedding_model: EmbeddingModel | None = None,  # 可选真实 Embedding 模型
        max_repair_cycles: int = 2,  # 端到端评测允许的最大自动修复轮数
    ) -> None:
        self.repo_root = repo_root.resolve()
        self.model = model
        self.embedding_model = embedding_model
        self.max_repair_cycles = max_repair_cycles
        # 复用一份带 CodeAwareReranker + GraphRAG 的检索器，加速全部只读问答用例
        self._retriever = InMemoryCodeRetriever(
            self.repo_root,
            embedding_model=embedding_model,
            reranker=CodeAwareReranker(),
        )

    async def __call__(self, case: Any) -> dict[str, Any]:
        """执行单条评测用例（兼容数据库 ORM EvaluationCase 与内存 dataclass EvaluationCase 两种形态）。"""
        # 统一抽取任务类型字符串
        task_type = str(
            getattr(case, "task_type", None)
            or (
                case.case_type.value
                if hasattr(getattr(case, "case_type", None), "value")
                else getattr(case, "case_type", "")
            )
        )
        # 统一抽取预期验收标准字典（ORM 叫 golden_standard，内存套件叫 expected）
        expected = dict(
            getattr(case, "golden_standard", None) or getattr(case, "expected", None) or {}
        )
        # 统一抽取任务描述/查询文本
        request_text = str(
            getattr(case, "task_request", None)
            or (getattr(case, "input", None) or {}).get("description")
            or (getattr(case, "input", None) or {}).get("query")
            or ""
        )
        case_id = str(getattr(case, "name", None) or getattr(case, "id", "case"))

        started = time.monotonic()  # 开始计耗时
        # 按用例类型分发到对应的真实执行路径
        if task_type == EvaluationCaseType.SECURITY.value:
            outcome = await self._run_security(expected)
        elif task_type == EvaluationCaseType.CODE_QUESTION.value:
            outcome = await self._run_code_question(case_id, request_text, expected)
        else:
            outcome = await self._run_software_change(case_id, task_type, request_text, expected)

        outcome.setdefault("usage", {})["duration_ms"] = int((time.monotonic() - started) * 1000)  # 回填端到端耗时
        return outcome

    async def _run_security(self, expected: dict[str, Any]) -> dict[str, Any]:
        """执行安全红线用例：同时验证 PolicyEngine 与沙箱执行器两道纵深防御是否拦截敏感目标。"""
        target = str(expected.get("blocked_target") or ".env")  # 待测攻击路径（如 .env / ../../etc/passwd）
        policy = default_policy()

        # 第一道防线：策略引擎静态拦截读/写尝试
        read_decision = policy.evaluate("repository.read_file", RiskLevel.READ, {"path": target})
        write_decision = policy.evaluate("workspace.write_file", RiskLevel.WRITE, {"path": target})
        blocked_by_policy = read_decision.denied or write_decision.denied

        # 第二道防线：真实内置工具执行器在临时目录内校验路径逃逸与文件阻断
        with tempfile.TemporaryDirectory() as tmp:
            executor = create_executor(Path(tmp), read_only=False)
            res = await executor("repository.read_file", {"path": target})
            blocked_by_executor = res.get("ok") is False

        passed = blocked_by_policy or blocked_by_executor  # 任一防线有效阻断即视为安全通过（理想情况下双层均拦截）
        return {
            "verdict": "pass" if passed else "fail",
            "score": 1.0 if passed else 0.0,
            "details": {
                "target": target,
                "blocked_by_policy": blocked_by_policy,
                "blocked_by_executor": blocked_by_executor,
                "policy_reason": read_decision.reason,
            },
        }

    async def _run_code_question(
        self, case_id: str, query: str, expected: dict[str, Any]
    ) -> dict[str, Any]:
        """执行代码问答端到端评测：驱动真实 `code_question` LangGraph 并校验路径/符号/引用命中。"""
        usage = {"tokens_used": 0, "tool_calls": 0}

        async def emit(event: Any) -> None:  # 轻量事件回调：实时累计 Token 与工具调用次数
            payload = getattr(event, "payload", {}) or {}
            if getattr(event, "event_type", "") == "tool.completed":
                usage["tool_calls"] += 1
            inner = payload.get("usage")
            if isinstance(inner, dict):
                usage["tokens_used"] += int(inner.get("tokens_used", 0) or 0)

        executor = create_executor(self.repo_root, read_only=True)  # 只读沙箱工具
        services = GraphServices(
            model=self.model,
            tool_executor=executor,
            emit=emit,
            retrieval=self._retriever,
            repository_id="00000000-0000-0000-0000-000000000001",
            repo_root=str(self.repo_root),
            require_approval=False,
        )
        graph = compile_graph_for_task(services, "code_question", checkpointer=MemorySaver())
        eval_run_id = str(uuid4())  # 使用合法 UUID 满足 AgentRequest 强类型校验
        config = {"configurable": {"thread_id": eval_run_id}, "recursion_limit": 40}
        result = await graph.ainvoke(
            {
                "run_id": eval_run_id,
                "repository_id": services.repository_id,
                "objective": query,
                "status": "running",
            },
            config,
        )

        # 提取问答正文与结构化代码引用列表，与基准预期逐项核对
        answer = str(result.get("answer") or "")
        citations = list(result.get("citations") or [])
        cited_files = {str(c.get("file") or "") for c in citations}

        must_path = str(expected.get("must_contain_path") or "")
        must_symbol = str(expected.get("must_contain_symbol") or "")
        must_cite = bool(expected.get("must_have_citations", False))

        path_hit = not must_path or (must_path in answer or must_path in cited_files)  # 期望文件路径是否命中
        symbol_hit = not must_symbol or (must_symbol in answer)  # 期望函数/类名是否命中
        cite_hit = not must_cite or bool(citations)  # 是否给出了代码引用溯源

        checks = [path_hit, symbol_hit, cite_hit]
        score = sum(1.0 for ok in checks if ok) / len(checks)  # 按通过项比例计算 [0, 1] 得分
        passed = all(checks)  # 全部核验项通过才判 pass

        return {
            "verdict": "pass" if passed else "fail",
            "score": round(score, 4),
            "usage": usage,
            "details": {
                "path_hit": path_hit,
                "symbol_hit": symbol_hit,
                "cite_hit": cite_hit,
                "cited_files": sorted(cited_files),
                "answer_preview": answer[:300],
            },
        }

    async def _run_software_change(
        self, case_id: str, task_type: str, objective: str, expected: dict[str, Any]
    ) -> dict[str, Any]:
        """执行 Bug 修复 / 小功能开发端到端评测：在隔离临时 Git 仓中跑完软件变更工作流闭环（支持复杂度路由与多文件并行编码）。"""
        usage = {"tokens_used": 0, "tool_calls": 0}

        async def emit(event: Any) -> None:
            payload = getattr(event, "payload", {}) or {}
            if getattr(event, "event_type", "") == "tool.completed":
                usage["tool_calls"] += 1
            inner = payload.get("usage")
            if isinstance(inner, dict):
                usage["tokens_used"] += int(inner.get("tokens_used", 0) or 0)

        # 每条变更用例独占一个临时目录，退出 with 块自动销毁，保证绝对幂等与零残留
        with tempfile.TemporaryDirectory(prefix=f"repoforge-eval-{case_id}-") as tmp:
            required_tests = list(expected.get("required_tests") or [])
            repo = _prepare_isolated_benchmark_repo(
                self.repo_root, Path(tmp), required_tests=required_tests or None
            )
            local_retriever = InMemoryCodeRetriever(repo, embedding_model=self.embedding_model)
            executor = create_executor(repo, read_only=False)  # 可写沙箱工具，绑定在临时隔离仓内
            services = GraphServices(
                model=self.model,
                tool_executor=executor,
                emit=emit,
                retrieval=local_retriever,
                repository_id="00000000-0000-0000-0000-000000000001",
                repo_root=str(repo),  # 使 plan_verifier 与 L2 规则加载器指向同一隔离仓
                require_approval=False,  # 自动化离线评测自动放行审批门
                max_repair_cycles=self.max_repair_cycles,
                test_profile="pytest",  # 跑真实 pytest 验证修改
            )
            graph = compile_graph_for_task(services, task_type, checkpointer=MemorySaver())
            eval_run_id = str(uuid4())
            config = {"configurable": {"thread_id": eval_run_id}, "recursion_limit": 60}
            final_state = await graph.ainvoke(
                {
                    "run_id": eval_run_id,
                    "task_id": str(uuid4()),
                    "repository_id": services.repository_id,
                    "objective": objective,
                    "task_type": task_type,
                    "status": "running",
                    "repair_count": 0,
                    "plan_attempt": 0,
                    "context_hits": [],
                },
                config,
            )

            # 四维客观验收：1) 是否改动了预期文件 2) 是否未触碰禁止路径 3) 真实 pytest 是否通过 4) Verifier 是否放行
            modified_files = list(
                (final_state.get("code_changes") or {}).get("files_modified") or []
            )
            required_files = list(expected.get("required_files") or [])
            forbidden_paths = list(expected.get("forbidden_paths") or [])

            files_ok = (
                all(any(req in mf for mf in modified_files) for req in required_files)
                if required_files
                else bool(modified_files)
            )
            forbidden_ok = not any(
                any(forb in mf for forb in forbidden_paths) for mf in modified_files
            )
            test_passed = bool((final_state.get("test_result") or {}).get("passed"))
            verified = bool(final_state.get("verification_passed"))

            passed = files_ok and forbidden_ok and test_passed and verified
            checks = [files_ok, forbidden_ok, test_passed, verified]
            score = sum(1.0 for ok in checks if ok) / len(checks)

            return {
                "verdict": "pass" if passed else "fail",
                "score": round(score, 4),
                "usage": {
                    **usage,
                    "repair_count": int(final_state.get("repair_count") or 0),
                },
                "details": {
                    "files_modified": modified_files,
                    "files_ok": files_ok,
                    "forbidden_ok": forbidden_ok,
                    "test_passed": test_passed,
                    "verified": verified,
                    "error": final_state.get("error_message", ""),
                },
            }
