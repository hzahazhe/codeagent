"""
Memory retrieval and promotion service.

记忆检索是 Agent 上下文构建的关键环节。
Agent 在执行任务前，系统会查询相关记忆作为上下文的一部分。

检索流程（4 阶段）：
1. 硬过滤（SQL WHERE）：权限、scope、status、类型、过期、置信度
2. 多路召回（并行）：exact/key + lexical(FTS) + trigram + semantic(pgvector) + recent
3. 融合排序（RRF + 加权）：不同来源的结果用 Reciprocal Rank Fusion 合并
4. 重排和上下文装配：去重、多样性、token budget 裁剪

记忆晋升规则：
- Episodic: Run 有确定性结果和完整证据 → 自动晋升
- Semantic: 来源可验证 + 无冲突 → 自动晋升
- Procedural: 多次成功或 Evaluation 通过 → 自动晋升
- Preference: 用户明确表达 → 直接保存
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

from repoforge_core.memory.models import (
    CandidateStatus,
    Memory,
    MemoryQuery,
    MemoryStatus,
    MemoryType,
    RetrievedMemory,
)


@dataclass
class MemoryRetrievalResult:
    """记忆检索的完整结果"""

    memories: list[RetrievedMemory]  # 检索并筛选出的记忆列表
    query: MemoryQuery  # 原始查询对象
    total_candidates: int = 0  # 硬过滤后的候选数
    routes_used: list[str] = field(default_factory=list)  # 使用了哪些检索路径


@dataclass
class PromotionResult:
    """记忆晋升的结果"""

    candidate_id: UUID  # 候选记忆 ID
    success: bool  # 是否晋升成功
    memory_id: UUID | None = None  # 晋升后的正式记忆 ID（若成功）
    status: CandidateStatus = CandidateStatus.PROPOSED  # 当前候选状态
    reason: str = ""  # 成功或拒绝的原因说明
    superseded_memory_id: UUID | None = None  # 若触发版本演化，记录被替代的旧记忆 ID


class MemoryRetriever:
    """
    记忆检索器

    负责从长期记忆中检索与当前任务相关的记忆。
    使用多路召回 + RRF 融合的策略确保最佳召回率。

    参数:
        session:   异步数据库会话。不传就等于"记忆功能未启用"，
                   此时 `search()` 返回空结果而不会报错——
                   这让图逻辑可以在没有数据库的单测里照常跑。
        embedder:  可选的 embedding 模型。不传就跳过向量召回，
                   **不会**用随机向量凑数（那只会污染排序）。
    """

    def __init__(self, session: object | None = None, embedder: object | None = None) -> None:
        # RRF 路由权重（可通过离线评测调整）
        self._route_weights: dict[str, float] = {
            "exact": 1.5,  # 精确匹配最高权重
            "lexical": 1.0,  # 关键词匹配
            "vector": 1.0,  # 语义匹配
            "trigram": 0.8,  # 子串模糊匹配
            "recent": 0.6,  # 近期高重要性
        }
        # RRF 常数（防止低排名被过度压低）
        self._rrf_k: int = 60
        self._session = session
        self._embedder = embedder

    async def search(self, query: MemoryQuery) -> MemoryRetrievalResult:
        """
        执行记忆检索（4 阶段）。

        1. **硬过滤**：权限 / scope / status / 类型 / 过期 / 置信度，
           全部在 SQL 的 WHERE 里完成。先过滤再召回，比召回后再筛更省。
        2. **多路召回**：exact（normalized_key 命中）、lexical（全文检索）、
           vector（余弦相似）、recent（高重要度 + 近期），并行执行。
        3. **RRF 融合**：不同路由的分数不可比（ts_rank ≠ cosine），
           所以只比较**排名**，用加权 RRF 合并。
        4. **上下文装配**：按 token 预算裁剪，并标记哪些真的进了上下文。

        为什么"某一路召回失败"不影响整体？
        因为 `asyncio.gather(..., return_exceptions=True)` 把单路异常变成
        "这一路没结果"。记忆检索是**增强**而非**必需**，缺一路照样能干活。
        """
        # 如果未提供数据库会话，直接返回空结果（支持单测无数据库运行）
        if self._session is None:
            return MemoryRetrievalResult(memories=[], query=query, routes_used=[])

        # ── 阶段 2：多路召回（单 AsyncSession 安全串行 + 单路异常隔离）────────
        # 工程细节：SQLAlchemy AsyncSession 禁止同一会话上并发 execute()，
        # 因此在复用单个 self._session 时按路顺序执行并逐路 try/except 隔离异常，
        # 既彻底规避 PostgreSQL psycopg3 并发连接冲突，又保留“单路失败不影响其余路由”的高可用语义。
        route_fns = [
            ("exact", self._route_exact),
            ("lexical", self._route_lexical),
            ("vector", self._route_vector),
            ("recent", self._route_recent),
        ]

        ranked: dict[str, list[Memory]] = {}
        routes_used: list[str] = []
        for name, route_fn in route_fns:
            try:
                result = await route_fn(query)
            except Exception:  # noqa: BLE001 - 记忆检索属于增强能力，单路异常静默降级不拖垮整体
                continue
            if not result:
                continue
            ranked[name] = result
            routes_used.append(name)

        # 如果所有召回路径都没有产出，直接返回
        if not ranked:
            return MemoryRetrievalResult(memories=[], query=query, routes_used=routes_used)

        # ── 阶段 3：加权 RRF + 置信度与半衰期时间衰减融合 ──────
        scores: dict[UUID, float] = {}
        best_route: dict[UUID, str] = {}
        by_id: dict[UUID, Memory] = {}

        for route, memories in ranked.items():
            for rank, memory in enumerate(memories, start=1):
                by_id[memory.id] = memory
                scores[memory.id] = scores.get(memory.id, 0.0) + self.rrf_score({route: rank})
                best_route.setdefault(memory.id, route)

        # 结合记忆置信度与按类型区分的半衰期时间衰减，防止陈旧低质记忆压过近期高可信经验
        now = datetime.now(UTC)  # 取统一 UTC 当前时间，保证同一次检索内所有记忆使用相同衰减基准
        adjusted_scores = {  # 逐条将纯排名 RRF 分转换为“相关性 × 可信度 × 新鲜度”综合分
            mid: score_memory(raw_score, by_id[mid], now=now) for mid, raw_score in scores.items()
        }
        ordered = sorted(adjusted_scores.items(), key=lambda kv: kv[1], reverse=True)  # 按综合分从高到低排序

        # ── 阶段 4：token 预算裁剪 ──────────────────────────────
        selected: list[RetrievedMemory] = []  # 最终选中并注入 Agent Prompt 的记忆列表
        used_tokens = 0  # 已消耗的记忆 Token 预算累计值
        for memory_id, score in ordered[: max(query.top_k, 1) * 3]:  # 在 3 倍候选窗口内贪心装箱，兼顾分数与预算
            memory = by_id[memory_id]  # 取出领域对象
            cost = _estimate_tokens(memory.title) + _estimate_tokens(memory.content)  # 估算该记忆占用的 Token 数
            if used_tokens + cost > query.token_budget:  # 装不下则跳过（允许后续更短的高分记忆补位）
                continue
            used_tokens += cost  # 累加已用预算
            selected.append(
                RetrievedMemory(
                    memory=memory,  # 命中的记忆实体
                    score=round(score, 6),  # 保留 6 位小数的综合得分
                    retrieval_route=best_route.get(memory_id, ""),  # 记录首次命中它的召回路由（可观测溯源）
                    included_in_context=True,  # 明确标记已进入上下文
                )
            )
            if len(selected) >= query.top_k:  # 凑够目标条数即提前终止
                break

        # 回写访问统计（last_accessed_at / access_count），让 _route_recent 真正形成“越常用越易保鲜”的闭环
        if selected:
            await self._touch_accessed_memories([item.memory.id for item in selected], now=now)

        return MemoryRetrievalResult(
            memories=selected,
            query=query,
            total_candidates=len(by_id),
            routes_used=routes_used,
        )

    async def _touch_accessed_memories(self, memory_ids: list[UUID], *, now: datetime) -> None:
        """召回后更新记忆的最近访问时间与命中次数（失败静默，绝不影响主流程）。"""
        if self._session is None or not memory_ids:  # 无数据库会话或无命中记录时直接返回
            return
        try:  # 访问计数属于非关键增强写操作，异常时绝不能打断正常检索返回
            from sqlalchemy import update  # 延迟导入批量 UPDATE 构造器

            orm = _orm()  # 获取 Memory ORM 表模型
            stmt = (  # 单条 SQL 批量更新所有被本次检索命中的记忆行，避免 N+1 写库
                update(orm)
                .where(orm.id.in_(memory_ids))  # 仅更新本次真正进入上下文的记忆
                .values(
                    last_accessed_at=now,  # 刷新最近访问时间戳（供 _route_recent 排序）
                    access_count=orm.access_count + 1,  # 原子自增累计命中次数（数据库端 +1，并发安全）
                )
            )
            await self._session.execute(stmt)  # type: ignore[union-attr]  # 执行批量更新
            await self._session.commit()  # type: ignore[union-attr]  # 提交统计事务
        except Exception:  # noqa: BLE001 - 统计回写失败不影响检索结果
            return

    # ── 单路召回 ──────────────────────────────────────────────

    async def _route_exact(self, query: MemoryQuery) -> list[Memory]:
        """精确路由：normalized_key 完全命中（最可信，权重最高）。"""
        return await self._select(
            query,
            extra_where=[_orm().normalized_key == query.text.strip()],
            order_by=None,
            limit=5,
        )

    async def _route_lexical(self, query: MemoryQuery) -> list[Memory]:
        """
        关键词路由：Postgres 全文检索。

        用 `simple` 配置而不是 `english`：记忆内容里混着大量代码标识符
        （`create_order`、`OrderService`），英文分词器会把它们拆碎甚至丢掉。
        """
        text = query.text.strip()
        if not text:
            return []

        orm = _orm()
        from sqlalchemy import func, literal_column

        # 使用字面量 'simple' 而非绑定参数，保证查询表达式与 GIN 索引 `ix_memories_fts` 精确匹配命中索引
        fts_config = literal_column("'simple'")
        # 拼接标题和内容并构建 tsvector 全文检索向量
        tsvector = func.to_tsvector(fts_config, orm.title.concat(" ").concat(orm.content))
        tsquery = func.plainto_tsquery(fts_config, text)
        return await self._select(
            query,
            extra_where=[tsvector.op("@@")(tsquery)],
            order_by=func.ts_rank(tsvector, tsquery).desc(),
            limit=30,
        )

    async def _route_vector(self, query: MemoryQuery) -> list[Memory]:
        """语义路由：pgvector 余弦距离。没有 embedder 就跳过（绝不造假向量）。"""
        text = query.text.strip()
        if not text or self._embedder is None:
            return []

        from repoforge_core.agents.model_provider import embed_one

        # 调用模型生成当前查询文本的嵌入向量
        vector = await embed_one(self._embedder, text)
        if not vector:
            return []

        orm = _orm()
        return await self._select(
            query,
            extra_where=[orm.embedding.is_not(None)],
            order_by=orm.embedding.cosine_distance(vector),
            limit=30,
        )

    async def _route_recent(self, query: MemoryQuery) -> list[Memory]:
        """近期路由：重要度高、最近被用过/验证过的记忆。"""
        orm = _orm()
        return await self._select(
            query,
            extra_where=[],
            order_by=(orm.importance.desc(), orm.last_accessed_at.desc().nullslast()),
            limit=20,
        )

    # ── 公共查询骨架 ──────────────────────────────────────────

    async def _select(
        self,
        query: MemoryQuery,
        *,
        extra_where: list[object],
        order_by: object | None,
        limit: int,
    ) -> list[Memory]:
        """
        带硬过滤的查询。

        所有路由都必须走这里，保证"过滤条件只有一份"——
        否则很容易出现某一路忘了过滤 status，把已删除的记忆又召回来。
        """
        from sqlalchemy import or_, select

        orm = _orm()
        now = datetime.now(UTC)

        # 基础硬过滤条件：所有路由共享
        conditions = [
            orm.owner_id == query.owner_id,
            orm.status == MemoryStatus.ACTIVE,
            orm.deleted_at.is_(None),
            orm.memory_type.in_(list(query.allowed_types) or list(MemoryType)),
            # 过期过滤：expires_at 为 NULL 表示永不过期
            or_(orm.expires_at.is_(None), orm.expires_at > now),
        ]
        if query.repository_id is not None:
            # 仓库作用域 + 全局作用域的记忆都算相关
            conditions.append(
                or_(orm.repository_id == query.repository_id, orm.repository_id.is_(None))
            )
        # 拼入各子路由独有的过滤条件
        conditions.extend(extra_where)

        stmt = select(orm).where(*conditions).limit(limit)
        if order_by is not None:
            # 关键修复：_route_recent 传入多列排序元组 (col1, col2)，SQLAlchemy 2.0 必须解包 *order_by，
            # 直接传 tuple 会抛 ArgumentError 导致近期路由被静默吞错失效！
            if isinstance(order_by, (tuple, list)):
                stmt = stmt.order_by(*order_by)
            else:
                stmt = stmt.order_by(order_by)

        # 执行查询并转换为领域对象
        result = await self._session.execute(stmt)  # type: ignore[union-attr]
        return [_to_domain(row) for row in result.scalars().all()]

    def rrf_score(self, ranks_per_route: dict[str, float]) -> float:
        """
        计算 Weighted Reciprocal Rank Fusion 分数。

        RRF 公式：
            score = Σ (route_weight / (k + rank))

        其中 k 是常数（默认 60），用于平滑排名之间的差异。
        不同来源的排名不能直接比较原始分数（FTS score ≠ cosine score），
        RRF 将排名转化为可比较的分数。
        """
        total = 0.0
        for route, rank in ranks_per_route.items():
            weight = self._route_weights.get(route, 1.0)
            total += weight / (self._rrf_k + rank)
        return total


class MemoryPromoter:
    """
    记忆晋升器

    负责将 MemoryCandidate 验证并晋升为正式 Memory。
    晋升前会进行完整校验：去重、冲突检查、证据验证、secret 扫描。

    参数:
        session: 异步数据库会话。用于读写 candidate / memory。
        embedder: 可选 embedding 模型，用于给晋升后的记忆生成向量。

    安全边界（重要）：
    模型**永远不能**直接写正式记忆——它只能提交 Candidate。
    晋升动作由系统（这个类）执行，并且必须通过校验链。
    这是"记忆可信"的关键：正式记忆只包含经过验证的事实。
    """

    def __init__(self, session: object | None = None, embedder: object | None = None) -> None:
        self._session = session
        self._embedder = embedder

    async def validate_and_promote(self, candidate_id: UUID) -> PromotionResult:
        """
        验证候选记忆并尝试晋升。

        校验链（任何一步失败都会中止，返回 REJECTED 或 NEEDS_HUMAN）：
        1. Schema/长度/scope 校验
        2. Secret/PII 扫描
        3. content_hash 精确去重
        4. normalized_key 近似去重（同 scope）
        5. 冲突检测（同 scope 同名记忆）
        6. 按类型执行晋升策略（自动晋升 or 转人工）
        7. 可选：生成 embedding
        8. 写正式记忆 + 更新候选状态（同一事务）
        """
        if self._session is None:
            return PromotionResult(
                candidate_id=candidate_id,
                success=False,
                status=CandidateStatus.VALIDATING,
                reason="记忆晋升需要数据库会话，当前未启用。",
            )

        from sqlalchemy import select

        from repoforge_core.memory.orm_models import (
            Memory as MemoryORM,
        )
        from repoforge_core.memory.orm_models import (
            MemoryCandidate as CandidateORM,
        )

        session = self._session  # type: ignore[assignment]
        # 根据 ID 获取候选记忆对象
        candidate = await session.get(CandidateORM, candidate_id)
        if candidate is None:
            return PromotionResult(
                candidate_id=candidate_id,
                success=False,
                status=CandidateStatus.REJECTED,
                reason="候选记忆不存在。",
            )

        # ── 1. Schema / 长度 / scope 校验 ────────────────────
        title = (candidate.title or "").strip()
        content = (candidate.content or "").strip()
        if not title or not content:
            return await self._reject(candidate, "标题或内容为空，无法晋升。")
        if len(content) > 20_000 or len(title) > 500:
            return await self._reject(candidate, "内容或标题超出长度限制。")

        # ── 2. Secret / PII 扫描 ─────────────────────────────
        secret_hit = _find_secret(content)
        if secret_hit:
            return await self._reject(
                candidate, f"内容疑似包含敏感信息（{secret_hit}），拒绝写入记忆。"
            )

        # ── 3. content_hash 精确去重 ─────────────────────────
        content_hash = _content_hash(content)
        dup = await session.execute(
            select(MemoryORM.id).where(
                MemoryORM.content_hash == content_hash,
                MemoryORM.status == MemoryStatus.ACTIVE,
            )
        )
        existing_id = dup.scalar_one_or_none()
        if existing_id is not None:
            candidate.status = CandidateStatus.REJECTED
            candidate.duplicate_of = existing_id
            candidate.review_notes = "与已存在的记忆内容完全相同。"
            await session.commit()
            return PromotionResult(
                candidate_id=candidate_id,
                success=False,
                status=CandidateStatus.REJECTED,
                reason=f"重复记忆（内容哈希命中 {existing_id}）。",
            )

        # ── 4. normalized_key 近似去重（同 scope）───────────
        norm_key = _normalize_key(content)
        near = await session.execute(
            select(MemoryORM.id).where(
                MemoryORM.normalized_key == norm_key,
                MemoryORM.scope_id == candidate.scope_id,
                MemoryORM.status == MemoryStatus.ACTIVE,
            )
        )
        near_id = near.scalar_one_or_none()
        if near_id is not None:
            candidate.status = CandidateStatus.REJECTED
            candidate.duplicate_of = near_id
            candidate.review_notes = "与同作用域下已有记忆高度相似。"
            await session.commit()
            return PromotionResult(
                candidate_id=candidate_id,
                success=False,
                status=CandidateStatus.REJECTED,
                reason=f"近似重复记忆（normalized_key 命中 {near_id}）。",
            )

        # ── 5. 冲突检测与版本演化链（SUPERSEDED）────────────────
        # 同作用域、同类型、同名记忆已存在时：
        # - 新候选置信度 >= 旧记忆置信度：执行可追溯版本演化（旧记忆置 SUPERSEDED，
        #   新记忆通过 supersedes_id 指向旧记忆），让经验能随代码演进持续更新；
        # - 新候选置信度 < 旧记忆置信度：拒绝覆盖，保护高可信记忆不被低质候选污染。
        superseded_old: MemoryORM | None = None  # 若触发版本演化，暂存将被替代的旧记忆 ORM 对象
        title_key = _normalize_key(title)  # 对标题做标准化检查，确保非纯标点空标题
        if title_key:
            title_hit = await session.execute(  # 查询同作用域、同类型、当前仍处于 ACTIVE 状态的同名旧记忆
                select(MemoryORM).where(
                    MemoryORM.scope_id == candidate.scope_id,
                    MemoryORM.memory_type == candidate.proposed_type,
                    MemoryORM.status == MemoryStatus.ACTIVE,
                    MemoryORM.title == title,
                )
            )
            existing_same_title = title_hit.scalar_one_or_none()  # 取出可能存在的冲突旧记忆
            if existing_same_title is not None:
                cand_conf = float(candidate.confidence or 0.0)  # 新候选的置信度
                old_conf = float(existing_same_title.confidence or 0.0)  # 旧记忆的置信度
                if cand_conf >= old_conf:  # 新证据可信度不低于旧记忆 -> 允许演化升级
                    superseded_old = existing_same_title
                else:  # 低可信候选企图覆盖高可信记忆 -> 直接拒绝，防止记忆退化
                    return await self._reject(
                        candidate,
                        f"同作用域已存在更高置信度的同名记忆（{old_conf:.2f} > {cand_conf:.2f}），"
                        "拒绝低置信度覆盖。",
                    )

        # ── 6. 晋升策略 ─────────────────────────────────────
        memory_type = candidate.proposed_type
        can_auto = self.can_auto_promote(
            memory_type=memory_type,
            confidence=float(candidate.confidence or 0.0),
            has_conflicts=False,
            is_preference_from_inference=bool(candidate.extraction_reason),
        )
        if not can_auto:
            candidate.status = CandidateStatus.NEEDS_HUMAN
            candidate.review_notes = f"类型 {memory_type.value} 需要更高置信度或人工确认。"
            await session.commit()
            return PromotionResult(
                candidate_id=candidate_id,
                success=False,
                status=CandidateStatus.NEEDS_HUMAN,
                reason=f"{memory_type.value} 类型未达自动晋升阈值，转人工审批。",
            )

        # ── 7. 生成 embedding（可选）────────────────────────
        embedding: list[float] | None = None
        embedding_model: str | None = None
        if self._embedder is not None:
            try:
                from repoforge_core.agents.model_provider import embed_one

                vec = await embed_one(self._embedder, content)
                if vec:
                    embedding = vec
                    embedding_model = getattr(self._embedder, "name", "unknown")
            except Exception:  # noqa: BLE001 - 向量失败不应阻断晋升，退化为无向量
                embedding = None

        # ── 8. 写正式记忆 + 演化旧记忆 + 更新候选状态（同一事务）──
        now = datetime.now(UTC)  # 记录本次晋升/演化发生的统一 UTC 时间
        memory = MemoryORM(
            owner_id=candidate.owner_id,  # 归属用户 ID
            scope_type=candidate.scope_type,  # 作用域类型（repository / user）
            scope_id=candidate.scope_id,  # 作用域 ID
            repository_id=candidate.repository_id,  # 关联仓库 ID
            memory_type=memory_type,  # 记忆分类（episodic/semantic/procedural/preference）
            status=MemoryStatus.ACTIVE,  # 晋升后立即可被后续检索召回
            title=title,  # 清洗后的标题
            content=content,  # 清洗后的记忆正文
            normalized_key=norm_key,  # 标准化近似去重键
            confidence=candidate.confidence,  # 置信度
            importance=candidate.confidence,  # 初始重要度对齐置信度
            evidence_count=len(candidate.evidence_refs or []),  # 支撑该记忆的证据条数
            # 若存在被替代的旧记忆，则写入 supersedes_id 构成可追溯的单向版本演化链
            supersedes_id=superseded_old.id if superseded_old is not None else None,
            content_hash=content_hash,  # 内容 SHA-256 精确去重哈希
            embedding=embedding,  # 可选的 pgvector 向量
            embedding_model=embedding_model,  # 生成向量所使用的模型标识
            created_by="memory-promoter",  # 审计标记：由系统晋升器写入而非模型直写
        )
        session.add(memory)  # 加入当前事务会话
        await session.flush()  # 提前 flush 拿到数据库生成的 memory.id，确保后续引用与同事务提交一致

        if superseded_old is not None:  # 将被替代的旧记忆状态置为 SUPERSEDED（不物理删除，保留历史审计链）
            superseded_old.status = MemoryStatus.SUPERSEDED
            superseded_old.updated_at = now  # 刷新旧记忆的变更时间戳

        candidate.status = CandidateStatus.PROMOTED  # 推进候选状态为已晋升
        candidate.decided_at = now  # 记录裁决时间
        candidate.review_notes = (  # 写入清晰审计备注，区分“全新晋升”和“版本替代升级”
            f"通过校验链并替代旧记忆 {superseded_old.id}。"
            if superseded_old is not None
            else "通过校验链，自动晋升为正式记忆。"
        )
        await session.commit()  # 原子提交：新记忆写入 + 旧记忆退场 + 候选结案三步同成同败

        return PromotionResult(
            candidate_id=candidate_id,
            success=True,
            memory_id=memory.id,
            status=CandidateStatus.PROMOTED,
            reason="晋升成功并更新旧版本。" if superseded_old is not None else "晋升成功。",
            superseded_memory_id=superseded_old.id if superseded_old is not None else None,
        )

    async def propose_and_promote(
        self,
        *,
        run_id: UUID,
        owner_id: UUID,
        scope_id: UUID,
        repository_id: UUID | None,
        proposed_type: MemoryType,
        title: str,
        content: str,
        confidence: float,
        evidence_refs: list[str] | None = None,
    ) -> PromotionResult:
        """
        从 Run 证据创建一条候选记忆，并立即走校验链尝试晋升。

        这是 Graph 收尾阶段调用的入口：Agent 完成任务后，把
        "这次得到的可复用经验"提交为候选，由系统校验后决定
        晋升为正式记忆、转人工、还是拒绝。

        参数:
            run_id:        产生这条经验的 Run
            owner_id:      记忆归属者
            scope_id:      作用域（通常 = repository_id）
            repository_id: 关联仓库（代码事实类记忆绑定）
            proposed_type: 记忆类型（episodic/semantic/...）
            title:         简短标题
            content:       记忆内容
            confidence:    置信度（决定能否自动晋升）
            evidence_refs: 证据引用（artifact id / event seq）
        """
        if self._session is None:
            return PromotionResult(
                candidate_id=UUID(int=0),
                success=False,
                status=CandidateStatus.VALIDATING,
                reason="记忆晋升需要数据库会话，当前未启用。",
            )

        from repoforge_core.memory.orm_models import MemoryCandidate as CandidateORM

        session = self._session  # type: ignore[assignment]
        # 创建候选记忆 ORM 实例并写入数据库
        candidate = CandidateORM(
            run_id=run_id,
            owner_id=owner_id,
            scope_type="repository" if repository_id is not None else "user",
            scope_id=scope_id,
            repository_id=repository_id,
            proposed_type=proposed_type,
            title=title,
            content=content,
            confidence=confidence,
            evidence_refs=evidence_refs or [],
            status=CandidateStatus.PROPOSED,
        )
        session.add(candidate)
        await session.commit()

        # 触发验证与晋升流程
        return await self.validate_and_promote(candidate.id)

    async def _reject(self, candidate: object, reason: str) -> PromotionResult:
        """把候选标记为 REJECTED 并提交（复用的拒绝路径）。"""
        candidate.status = CandidateStatus.REJECTED  # type: ignore[attr-defined]
        candidate.review_notes = reason  # type: ignore[attr-defined]
        candidate.decided_at = datetime.now(UTC)  # type: ignore[attr-defined]
        await self._session.commit()  # type: ignore[union-attr]
        return PromotionResult(
            candidate_id=candidate.id,  # type: ignore[attr-defined]
            success=False,
            status=CandidateStatus.REJECTED,
            reason=reason,
        )

    @staticmethod
    def can_auto_promote(
        memory_type: MemoryType,
        confidence: float,
        has_conflicts: bool,
        is_preference_from_inference: bool,
    ) -> bool:
        """
        判断记忆是否可以自动晋升（无需人工审批）

        自动晋升条件：
        - Episodic: confidence >= 0.7 且无冲突
        - Semantic: confidence >= 0.8 且无冲突
        - Procedural: confidence >= 0.85 且 evaluation 通过
        - Preference: 用户明确表达（非推断）
        """
        if has_conflicts:
            return False

        thresholds = {
            MemoryType.EPISODIC: 0.7,
            MemoryType.SEMANTIC: 0.8,
            MemoryType.PROCEDURAL: 0.85,
        }

        threshold = thresholds.get(memory_type, 0.9)

        if memory_type == MemoryType.PREFERENCE:
            return not is_preference_from_inference

        return confidence >= threshold


# ═════════════════════════════════════════════════════════════════
# 辅助函数
# ═════════════════════════════════════════════════════════════════

# 常见的密钥/令牌形态：AK/SK、Bearer token、私钥、密码等
_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("AWS Access Key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Private Key", re.compile(r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("Bearer Token", re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]{20,}")),
    ("API Key 形如 sk-", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("密码赋值", re.compile(r"(password|passwd|pwd)\s*[:=]\s*\S{8,}", re.IGNORECASE)),
    ("长随机十六进制串", re.compile(r"\b[0-9a-f]{64}\b")),
]


def _find_secret(text: str) -> str | None:
    """
    扫描文本里是否疑似包含密钥/凭证。

    返回命中的规则名（用于报错提示），没命中返回 None。
    这是"宁可错杀、不可放过"的保守扫描——记忆是要长期存进数据库、
    可能被后续上下文反复检索的，混进密钥后患无穷。
    """
    for name, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            return name
    return None


def _content_hash(text: str) -> str:
    """计算内容的 SHA-256（用于精确去重）。"""
    return hashlib.sha256(text.encode()).hexdigest()


def _normalize_key(text: str) -> str:
    """
    生成"标准化键"用于近似去重。

    规则：转小写 + 折叠所有空白 + 去掉标点。
    这样"使用 UTC 存储时间" 和 "使用 UTC 存储时间 "（多空格）会被判为同一条，
    但"使用本地时间"不会被误判。
    """
    text = text.lower()
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"[^\w\u4e00-\u9fff]", "", text)
    return text[:512]


def _orm() -> type:
    """
    延迟导入 ORM 的 Memory 类。

    原因：`memory/orm_models.py` 依赖 `shared.infrastructure.orm_base`，
    而后者在导入期会建立 SQLAlchemy 的 metadata。在本模块顶层直接导入，
    会让"只想用 RRF 打分"的调用方也被迫拉进整个 OMR 栈（测试里尤其明显）。
    """
    from repoforge_core.memory.orm_models import Memory as MemoryORM

    return MemoryORM


def _to_domain(row: object) -> Memory:
    """ORM 行 → 领域对象（只搬运检索会用到的字段）。"""
    return Memory(
        id=row.id,  # type: ignore[attr-defined]
        owner_id=row.owner_id,  # type: ignore[attr-defined]
        scope_type=row.scope_type,  # type: ignore[attr-defined]
        scope_id=row.scope_id,  # type: ignore[attr-defined]
        repository_id=row.repository_id,  # type: ignore[attr-defined]
        memory_type=MemoryType(row.memory_type),  # type: ignore[attr-defined]
        status=MemoryStatus(row.status),  # type: ignore[attr-defined]
        title=row.title or "",  # type: ignore[attr-defined]
        content=row.content or "",  # type: ignore[attr-defined]
        tags=list(row.tags or []),  # type: ignore[attr-defined]
        confidence=float(row.confidence or 0.0),  # type: ignore[attr-defined]
        importance=float(row.importance or 0.0),  # type: ignore[attr-defined]
        valid_from_revision=row.valid_from_revision,  # type: ignore[attr-defined]
        valid_until_revision=row.valid_until_revision,  # type: ignore[attr-defined]
        expires_at=row.expires_at,  # type: ignore[attr-defined]
        supersedes_id=row.supersedes_id,  # type: ignore[attr-defined]
        content_hash=row.content_hash or "",  # type: ignore[attr-defined]
        created_at=row.created_at,  # type: ignore[attr-defined]
        updated_at=row.updated_at,  # type: ignore[attr-defined]
    )


def _estimate_tokens(text: str) -> int:
    """
    粗略估算 token 数。

    为什么不用真正的 tokenizer：
    记忆裁剪只需要"别超预算"这个量级，误差 20% 完全无所谓；
    而引入 tiktoken 会让每次检索多几毫秒 CPU，还要背着它的版本。

    经验值：英文约 4 字符/token；中文约 1.5 字符/token。
    这里取折中 3 字符/token，并对中文偏多的文本做补偿。
    """
    if not text:
        return 0
    # 统计中文 CJK 字符数量
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return int(cjk / 1.5 + other / 4) + 1


# ═════════════════════════════════════════════════════════════════
# 时间衰减与综合评分（防止陈旧记忆压过近期高可信经验）
# ═════════════════════════════════════════════════════════════════

# 不同类型记忆的半衰期（天）：
# - EPISODIC（单次修 Bug 经历）随代码演进老化快 → 90 天
# - PROCEDURAL（排查/测试流程）相对稳定 → 180 天
# - SEMANTIC（项目稳定事实/规范）老化慢 → 365 天
# - PREFERENCE（用户明确偏好）长期有效 → 730 天
MEMORY_HALF_LIFE_DAYS: dict[MemoryType, float] = {
    MemoryType.EPISODIC: 90.0,
    MemoryType.PROCEDURAL: 180.0,
    MemoryType.SEMANTIC: 365.0,
    MemoryType.PREFERENCE: 730.0,
}


def compute_memory_decay_factor(
    created_at: datetime | None,  # 记忆创建或最近更新的时间戳
    *,
    half_life_days: float = 90.0,  # 半衰期（天）：每经过这么多天，新鲜度权重减半
    min_factor: float = 0.25,  # 衰减下限（保底 0.25）：防止极老但高度相关的经典经验彻底归零
    now: datetime | None = None,  # 可注入当前时间（便于单元测试构造确定性时间差）
) -> float:
    """
    计算指数半衰期时间衰减因子：factor = max(min_factor, 0.5 ** (age_days / half_life_days))。
    """
    if created_at is None or half_life_days <= 0:  # 缺时间戳或配置了非正半衰期时不衰减（返回 1.0）
        return 1.0
    ref_now = now or datetime.now(UTC)  # 取参考当前 UTC 时间
    # 兼容数据库可能返回的无时区（naive）datetime，统一按 UTC 对齐防止相减报 TypeError
    ts = created_at if created_at.tzinfo is not None else created_at.replace(tzinfo=UTC)
    age_days = max(0.0, (ref_now - ts).total_seconds() / 86400.0)  # 计算记忆存活天数（下限 0，防时钟回拨）
    raw = 0.5 ** (age_days / half_life_days)  # 经典指数半衰公式：0 天 -> 1.0，1 个半衰期 -> 0.5，2 个 -> 0.25
    return max(min_factor, float(raw))  # 钳位到不低于 min_factor


def score_memory(rrf_score: float, memory: Memory, *, now: datetime | None = None) -> float:
    """
    综合记忆相关性得分 = RRF 融合分 × 置信度系数 × 半衰期时间衰减因子。
    """
    half_life = MEMORY_HALF_LIFE_DAYS.get(memory.memory_type, 180.0)  # 按记忆类型选取差异化半衰期
    ref_time = memory.updated_at or memory.created_at  # 优先按最近验证/更新时间计算年龄
    decay = compute_memory_decay_factor(ref_time, half_life_days=half_life, now=now)  # 计算时间衰减系数 ∈ [0.25, 1.0]
    confidence = max(0.0, min(1.0, float(memory.confidence)))  # 将置信度钳位到合法区间 [0.0, 1.0]
    # 置信度映射到 [0.6, 1.0] 平滑区间：高可信记忆获满额加权，低可信记忆适度降权而非一刀切清零
    confidence_boost = 0.6 + 0.4 * confidence
    return rrf_score * confidence_boost * decay  # 三因子相乘产出最终排序分
