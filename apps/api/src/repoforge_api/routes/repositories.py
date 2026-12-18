"""
仓库 API 路由 ──────────────────────────────────────────────

处理代码仓库的导入、查询、重索引与混合代码检索:
- POST   /api/v1/repositories                导入本地仓库并触发首次异步索引
- POST   /api/v1/repositories/{id}/reindex   重新索引仓库（代码更新后使用）
- GET    /api/v1/repositories                仓库列表（分页）
- GET    /api/v1/repositories/{id}           仓库详情与索引状态
- POST   /api/v1/repositories/{id}/search    混合代码检索（全文 + 向量语义 + 符号）

校招面试学习要点:
1. 分层架构（薄路由层）：路由只做 HTTP 协议转换、参数校验与依赖装配，核心检索与索引逻辑下沉到 `repoforge_core`。
2. 路径遍历安全防护（Path Traversal Defense）：导入本地路径时用 `Path.resolve()` 消除 `..` 和软链接，
   再用 `relative_to(allowed_root)` 强制校验必须位于白名单根目录内，防止把 `/etc`、`~/.ssh` 塞进系统索引。
3. 事务性发件箱（Transactional Outbox）：`session.flush()` 先拿到数据库生成的 `repo.id`，
   然后在同一事务中写入 `OutboxMessage`，最后统一 `commit()`，杜绝"仓库建了但索引消息丢了"。
4. 优雅降级（Graceful Degradation）：混合检索里如果 Embedding 模型初始化失败（例如未配 API Key），
   捕获异常并把 `embedding` 置为 `None`，自动降级为全文+符号两路召回，保证服务高可用。
"""

# 启用 PEP 563 延迟求值类型注解
from __future__ import annotations

# Annotated 配合 FastAPI Depends 声明依赖注入
from typing import Annotated
# UUID 用于仓库主键强类型校验
from uuid import UUID

# APIRouter 组织路由；Depends 依赖注入；HTTPException 返回错误；Query 声明查询参数约束
from fastapi import APIRouter, Depends, HTTPException, Query
# BaseModel 定义 DTO；Field 声明字段长度、范围约束和文档描述
from pydantic import BaseModel, Field
# Repository ORM 模型与仓库索引状态枚举（如 REGISTERED / INDEXING / READY）
from repoforge_core.repositories.domain.models import Repository, RepositoryStatus
# HybridRetrievalEngine 三路混合检索引擎；RetrievalHit 命中结果；RetrievalRequest 检索入参
from repoforge_core.retrieval.engine import HybridRetrievalEngine, RetrievalHit, RetrievalRequest
# get_session 注入每个请求独立的 SQLAlchemy 异步会话
from repoforge_core.shared.infrastructure.database import get_session
# AsyncSession 异步数据库会话类型
from sqlalchemy.ext.asyncio import AsyncSession

# 创建仓库子路由器，统一前缀 /api/v1/repositories
router = APIRouter(prefix="/api/v1/repositories", tags=["repositories"])


# ═════════════════════════════════════════════════════════════════
# DTO（数据传输对象）—— 输入和输出模型
# ═════════════════════════════════════════════════════════════════


class RepositoryCreateRequest(BaseModel):
    """导入本地仓库请求 DTO。"""

    name: str = Field(..., min_length=1, max_length=255, description="仓库显示名称")  # 仓库名称，非空且限制最大长度
    source_path: str = Field(
        ..., min_length=1, max_length=1024, description="本地 Git 仓库绝对路径"
    )  # 本地文件系统路径
    language: str | None = Field(None, description="主要编程语言")  # 可选：主语言提示（如 python / typescript）


class RepositoryResponse(BaseModel):
    """仓库响应 DTO（列表项与详情页共用）。"""

    id: UUID                     # 仓库唯一 UUID
    name: str                    # 仓库显示名
    source_path: str             # 规范化后的本地绝对路径
    status: str                  # 当前状态（如 registered / indexing / ready / failed）
    language: str | None = None  # 主要编程语言
    default_branch: str = "main"  # 默认 Git 分支名

    # 允许 Pydantic v2 直接从 SQLAlchemy ORM 实例属性构造响应对象
    model_config = {"from_attributes": True}


class RepositoryListResponse(BaseModel):
    """仓库分页列表响应 DTO（前端表格通用的 items + total 结构）。"""

    items: list[RepositoryResponse]  # 当前页的仓库列表
    total: int                       # 仓库总记录数


class SearchRequest(BaseModel):
    """混合代码检索请求 DTO。"""

    query: str = Field(..., min_length=1, description="检索查询文本")  # 检索词或自然语言问题，禁止空查询
    file_patterns: list[str] = Field(default_factory=list, description="文件过滤，如 ['*.py']")  # 可选的文件 glob 过滤
    top_k: int = Field(default=10, ge=1, le=50)  # 最多返回几条命中片段（1~50 防止响应过大）
    token_budget: int = Field(default=6000, ge=100, le=20000)  # 返回上下文的 Token 预算上限，避免撑爆 LLM 上下文窗口


class SearchHitResponse(BaseModel):
    """单条代码检索命中片段 DTO。"""

    text: str                         # 命中的代码片段文本
    file_path: str                    # 所属文件相对路径
    start_line: int                   # 片段起始行号（便于前端跳转高亮或 Agent 精准编辑）
    end_line: int                     # 片段结束行号
    symbol_name: str | None = None    # 命中的代码符号名（函数/类名，AST 解析得到）
    symbol_kind: str | None = None    # 符号类型（function / class / method 等）
    score: float                      # 融合排序后的相关性得分（如 RRF 融合分）

    @classmethod
    def from_hit(cls, hit: RetrievalHit) -> SearchHitResponse:
        """工厂方法：将领域层检索结果 RetrievalHit 映射为接口层 SearchHitResponse。"""
        return cls(
            text=hit.text,                # 代码内容
            file_path=hit.file_path,      # 文件路径
            start_line=hit.start_line,    # 起始行号
            end_line=hit.end_line,        # 结束行号
            symbol_name=hit.symbol_name,  # 符号名称
            symbol_kind=hit.symbol_kind,  # 符号种类
            score=hit.score,              # 相关性得分
        )


class SearchResponse(BaseModel):
    """代码检索响应 DTO。"""

    hits: list[SearchHitResponse]  # 按相关性降序排列的命中列表
    total: int                     # 命中总数
    retrieval_time_ms: int = 0     # 本次检索端到端耗时（毫秒），便于性能观测与前端展示


# ═════════════════════════════════════════════════════════════════
# 路由实现
# ═════════════════════════════════════════════════════════════════


# 注册 POST /api/v1/repositories；创建资源成功返回 HTTP 201 Created
@router.post("", status_code=201, response_model=RepositoryResponse)
async def create_repository(
    body: RepositoryCreateRequest,  # 导入仓库请求体
    session: Annotated[AsyncSession, Depends(get_session)],  # 异步数据库会话
) -> RepositoryResponse:
    """
    导入本地仓库。

    系统会依次执行:
    1. 校验路径存在且位于允许的根目录下（安全边界：防止目录穿越读取敏感系统目录）
    2. 在数据库注册仓库记录
    3. 同事务写入 OutboxMessage → Relay 投递到 Celery 异步执行代码索引
       （索引涉及 AST 解析与向量化，耗时较长，绝不能阻塞当前 HTTP 请求）
    """
    # 局部导入 Path、OutboxMessage 和全局配置，减少模块顶层耦合
    from pathlib import Path

    from repoforge_core.runs.orm_models import OutboxMessage
    from repoforge_core.shared.infrastructure.settings import settings as app_settings

    # expanduser() 展开 `~`，resolve() 解析所有 `..` 与符号链接得到真实规范化绝对路径
    source = Path(body.source_path).expanduser().resolve()
    # 必须是真实存在的目录，否则返回 400 Bad Request
    if not source.is_dir():
        raise HTTPException(status_code=400, detail=f"路径不存在或不是目录: {source}")

    # 安全校验（防路径遍历攻击）：将白名单根目录同样 resolve() 规范化
    allowed_root = Path(app_settings.allowed_repo_roots).resolve()
    try:
        # relative_to() 检查 source 是否严格位于 allowed_root 子树下；
        # 注意不能用字符串 startswith 判断，因为 "/data/repo2" 会绕过 "/data/repo" 前缀检查！
        source.relative_to(allowed_root)
    except ValueError as exc:
        # 越界路径返回 403 Forbidden，并用 `from exc` 保留原始异常链便于服务端日志排错
        raise HTTPException(
            status_code=403,
            detail=f"仓库必须位于允许的根目录下: {allowed_root}",
        ) from exc

    # 构造 Repository ORM 实体，初始状态设为 REGISTERED（已注册、待索引）
    repo = Repository(
        name=body.name,
        source_path=str(source),           # 存储规范化后的绝对路径，避免同一目录不同写法重复混淆
        language=body.language,
        status=RepositoryStatus.REGISTERED,
    )
    # 加入当前会话的待插入集合
    session.add(repo)
    # 关键：flush() 将 INSERT 发送到数据库但不提交事务，目的是提前拿到数据库/默认值生成的 repo.id
    await session.flush()

    # 在同一个数据库事务内写入 OutboxMessage（Transactional Outbox 模式），
    # 事务提交后由后台 Relay 扫描并投递到 Celery 索引队列，保证数据库状态与异步任务强一致
    session.add(
        OutboxMessage(
            topic="repository.index.requested",   # 索引请求事件主题
            key=str(repo.id),                     # 按仓库 ID 关联/分区
            payload={"repository_id": str(repo.id)},  # 告知索引 Worker 要处理哪个仓库
        )
    )
    # 原子提交：仓库记录与发件箱消息同成功、同回滚
    await session.commit()
    # 刷新 ORM 对象以加载数据库服务端生成的字段（如 created_at / default_branch）
    await session.refresh(repo)

    # 校验并序列化为响应 DTO 返回
    return RepositoryResponse.model_validate(repo)


# 注册 POST /api/v1/repositories/{repository_id}/reindex；返回 202 Accepted 表示异步重索引已受理
@router.post("/{repository_id}/reindex", status_code=202)
async def reindex_repository(
    repository_id: UUID,  # 目标仓库 UUID
    session: Annotated[AsyncSession, Depends(get_session)],  # 异步数据库会话
) -> dict[str, str]:
    """
    重新索引仓库（本地代码拉取更新后手动触发）。

    多版本索引设计：每次索引产生新的 Revision，旧版本快照保留，
    从而保证正在基于旧索引运行的 Agent 任务不会中途读到不一致的碎片数据。
    """
    # 局部导入 OutboxMessage 模型
    from repoforge_core.runs.orm_models import OutboxMessage

    # 按主键查找目标仓库
    repo = await session.get(Repository, repository_id)
    # 仓库不存在返回 404 Not Found
    if repo is None:
        raise HTTPException(status_code=404, detail="仓库不存在")

    # 重置仓库状态为 REGISTERED，标识正在等待新一轮索引
    repo.status = RepositoryStatus.REGISTERED
    # 同事务写入重索引 Outbox 消息，保证状态变更与触发信号原子落库
    session.add(
        OutboxMessage(
            topic="repository.index.requested",
            key=str(repo.id),
            payload={"repository_id": str(repo.id)},
        )
    )
    # 提交事务
    await session.commit()
    # 返回 202 受理回执
    return {"status": "index_requested", "repository_id": str(repository_id)}


# 注册 GET /api/v1/repositories
@router.get("", response_model=RepositoryListResponse)
async def list_repositories(
    session: Annotated[AsyncSession, Depends(get_session)],  # 异步数据库会话
    cursor: str | None = Query(None, description="分页游标"),  # 预留游标分页参数
    limit: int = Query(20, ge=1, le=100),  # 每页条数，范围 1~100
) -> RepositoryListResponse:
    """
    获取仓库列表（分页）。

    面试考点：为什么设计上预留游标分页（cursor pagination）而不是 offset/limit？
    传统 `OFFSET N` 在深分页时数据库仍需扫描并丢弃前 N 行（O(N) 性能退化），且新数据插入会导致翻页重复/漏行；
    游标分页基于排序键（如 created_at + id）走索引范围扫描，性能稳定 O(1)。
    """
    # 局部导入 SQLAlchemy 聚合函数 func 与查询构造器 select
    from sqlalchemy import func, select

    # 按创建时间倒序查询最近 limit 条仓库记录
    stmt = select(Repository).order_by(Repository.created_at.desc()).limit(limit)
    if cursor:
        # MVP 简化占位：后续应解码 cursor 中的 (created_at, id) 并附加 WHERE 过滤条件
        pass

    # 执行列表查询
    result = await session.execute(stmt)
    # 提取当前页的 Repository ORM 实体
    repos = result.scalars().all()

    # 单独查总数用于前端分页条展示（select(func.count()).select_from(Repository) 是 SQLAlchemy 2.0 推荐写法）
    count_stmt = select(func.count()).select_from(Repository)
    # scalar() 返回单个聚合值，None 时兜底 0
    total = (await session.execute(count_stmt)).scalar() or 0

    # 组装分页列表响应
    return RepositoryListResponse(
        items=[RepositoryResponse.model_validate(r) for r in repos],
        total=total,
    )


# 注册 GET /api/v1/repositories/{repository_id}
@router.get("/{repository_id}", response_model=RepositoryResponse)
async def get_repository(
    repository_id: UUID,  # 目标仓库 UUID
    session: Annotated[AsyncSession, Depends(get_session)],  # 异步数据库会话
) -> RepositoryResponse:
    """
    获取单个仓库详情和索引状态。
    """
    # 局部导入 select
    from sqlalchemy import select

    # 构造按主键精确查询语句
    stmt = select(Repository).where(Repository.id == repository_id)
    # 异步执行查询
    result = await session.execute(stmt)
    # scalar_one_or_none()：查到一条返回实体，查不到返回 None，多于一条会抛异常（主键唯一不会多于一条）
    repo = result.scalar_one_or_none()

    # 未找到返回 404 Not Found
    if repo is None:
        raise HTTPException(status_code=404, detail="仓库不存在")

    # 转换为响应 DTO 返回
    return RepositoryResponse.model_validate(repo)


# 注册 POST /api/v1/repositories/{repository_id}/search
@router.post("/{repository_id}/search", response_model=SearchResponse)
async def search_repository(
    repository_id: UUID,  # 要检索的仓库 UUID
    body: SearchRequest,  # 检索词、文件过滤、top_k 与 token_budget 参数
    session: Annotated[AsyncSession, Depends(get_session)],  # 异步数据库会话
) -> SearchResponse:
    """
    混合代码检索——结合全文（BM25/FTS）、向量语义（Embedding）和 AST 符号三路召回与融合排序。

    这是人类用户和 Agent 共用的统一检索入口：
    - 人类在前端搜"订单创建接口在哪"，直接拿到文件与精准行号；
    - Agent 在 LangGraph 节点里检索代码上下文，底层也是走同一个 `HybridRetrievalEngine`。

    注意：必须把当前请求的 `session` 和 `embedding_model` 注入引擎，
    否则底层数据库查询或向量召回无法工作。
    """
    # 局部导入计时模块、Embedding 工厂、AST 图谱构建器、代码感知重排器与系统配置
    import time
    from pathlib import Path

    from repoforge_core.agents.model_provider import create_embedding_model
    from repoforge_core.graphrag.code_graph import build_code_graph
    from repoforge_core.retrieval.reranker import CodeAwareReranker
    from repoforge_core.shared.infrastructure.settings import settings as app_settings

    # 先校验目标仓库存在，避免对不存在的仓库白跑 Embedding 请求浪费 API 费用
    repo = await session.get(Repository, repository_id)
    if repo is None:
        raise HTTPException(status_code=404, detail="仓库不存在")

    # 面试细节：测耗时必须用单调时钟 time.monotonic()，而不要用 time.time()！
    # 因为 wall-clock（time.time）会受 NTP 校时或系统改时间影响出现倒退或跳变，monotonic 只增不减。
    start = time.monotonic()

    # 完整传递解析后的 Embedding 配置（含 api_key / base_url / dim / timeout / max_retries），
    # 避免切换真实 DeepSeek/OpenAI 时因漏传密钥导致静默降级；若确实未配置密钥仍优雅降级为 None
    try:
        embedding = create_embedding_model(
            app_settings.resolved_embedding_provider,  # 优先独立 embedding_provider，未配则回退 model_provider
            app_settings.embedding_model,  # 嵌入模型名
            dim=app_settings.embedding_dimensions,  # 向量维度（对齐 pgvector 列定义）
            api_key=app_settings.resolved_embedding_api_key,  # 明文 API Key（来自 SecretStr）
            base_url=app_settings.resolved_embedding_base_url,  # OpenAI 兼容网关地址
            timeout_seconds=app_settings.model_timeout_seconds,  # 请求超时秒数
            max_retries=app_settings.model_max_retries,  # 瞬时错误重试次数
        )
    except Exception:  # noqa: BLE001 - 没有 embedding 就降级为其余召回通道
        embedding = None

    # 若仓库本地目录可访问，实时构建零成本 AST Code GraphRAG（亚毫秒级）作为第四路召回
    graph_retriever = None
    if repo.source_path and Path(repo.source_path).is_dir():
        try:
            graph_retriever, _ = build_code_graph(repo.source_path, repository_id=repo.id)
        except Exception:  # noqa: BLE001 - 建图失败降级为三路检索，不影响主链路
            graph_retriever = None

    # 实例化与 Worker 完全一致的四路混合检索引擎 + CodeAwareReranker 二阶段精排，
    # 确保前端搜代码与 Agent 内部检索享有同等的 Recall@3 / MRR 质量
    engine = HybridRetrievalEngine(
        session=session,
        embedding_model=embedding,
        graph_retriever=graph_retriever,
        reranker=CodeAwareReranker(),
    )
    # 构造领域层的检索请求值对象
    request = RetrievalRequest(
        query=body.query,                  # 检索文本
        repository_id=repository_id,       # 限定仓库范围
        file_patterns=body.file_patterns,  # 文件过滤模式
        top_k=body.top_k,                  # 返回条数上限
        token_budget=body.token_budget,    # Token 预算裁剪上限
    )
    # 异步执行三路召回、RRF 融合与预算裁剪
    hits = await engine.search(request)

    # 计算本次检索耗时（毫秒）
    elapsed_ms = int((time.monotonic() - start) * 1000)

    # 组装并返回检索响应
    return SearchResponse(
        hits=[SearchHitResponse.from_hit(h) for h in hits],  # 领域命中对象转 API DTO
        total=len(hits),                                     # 实际返回的命中条数
        retrieval_time_ms=elapsed_ms,                        # 端到端检索耗时（ms）
    )
