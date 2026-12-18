"""
评测 API 路由 ────────────────────────────────────────────────

评测是 RepoForge 的"质量门禁"：用一组固定用例反复跑 Agent，
量化回答"这次改动（换 Prompt / 换模型 / 改 Graph）到底让 Agent 变好了还是变差了"。

接口：
- POST /api/v1/evaluations/search        查询历史评测运行
- POST /api/v1/evaluations/run           触发一次评测（异步，交给 Worker）
- POST /api/v1/evaluations/{id}/results  查看某次评测的逐用例结果

校招面试重点：
1. 为什么触发评测也是"写 Outbox"而不是在 HTTP 请求里同步跑完？
   一次评测往往包含数十个用例，耗时数分钟。若在 Web 进程里同步执行：
   (1) 阻塞请求响应，前端长时间转圈；
   (2) 超过 Nginx/网关超时时间后连接被掐断，但后台任务仍在跑，前端状态彻底失真；
   (3) 重计算占满 Web 实例资源，拖垮普通在线业务接口。
   因此这里只落一条 OutboxMessage 立即返回，由独立 Worker 异步执行，前端通过 /search 轮询进度。
2. 查询列表时如何避免经典的 N+1 SQL 问题？
   见下方 `_suite_names`：先收集本页所有 `suite_id` 集合，再用一次 `WHERE id IN (...)` 批量查出套件名。
"""

# 启用 PEP 563 延迟求值类型注解
from __future__ import annotations

# datetime 用于评测创建/开始/完成时间戳字段类型
from datetime import datetime
# Annotated 配合 Depends 注入异步数据库会话
from typing import Annotated
# UUID 用于评测运行、套件、用例的主键类型校验
from uuid import UUID

# APIRouter 组织路由；Depends 依赖注入；HTTPException 返回标准 HTTP 错误
from fastapi import APIRouter, Depends, HTTPException
# BaseModel 定义 DTO；Field 用于声明默认值工厂与校验边界
from pydantic import BaseModel, Field
# 导入评测领域的五个核心 ORM 模型/枚举：用例、单用例结果、评测运行、运行状态、评测套件
from repoforge_core.evaluations.orm_models import (
    EvaluationCase,
    EvaluationResult,
    EvaluationRun,
    EvaluationRunStatus,
    EvaluationSuite,
)
# OutboxMessage 用于事务性发件箱，异步通知 Worker 启动评测
from repoforge_core.runs.orm_models import OutboxMessage
# get_session 注入每个请求独立的 SQLAlchemy 异步会话
from repoforge_core.shared.infrastructure.database import get_session
# select 构造 SQLAlchemy 2.0 异步查询语句
from sqlalchemy import select
# AsyncSession 异步会话类型
from sqlalchemy.ext.asyncio import AsyncSession

# 创建评测子路由器，前缀 /api/v1/evaluations
router = APIRouter(prefix="/api/v1/evaluations", tags=["evaluations"])


class EvaluationRunItem(BaseModel):
    """一次评测运行的摘要信息 DTO（列表页与详情页公共基类）。"""

    id: UUID                                       # 评测运行 ID
    suite_id: UUID                                 # 所属评测套件 ID
    suite_name: str = ""                           # 关联查出的评测套件名称（冗余展示字段）
    graph_version: str = ""                        # 本次评测对应的 Agent Graph 版本号（用于对比回归）
    prompt_version: str = ""                       # 本次评测对应的 Prompt 版本号
    status: str = "pending"                        # 运行状态：pending / running / completed / failed
    summary: dict = Field(default_factory=dict)    # 汇总指标（如通过率、平均分、总耗时等）
    created_at: datetime | None = None             # 创建时间
    started_at: datetime | None = None             # Worker 开始执行时间
    completed_at: datetime | None = None           # 执行完成时间


class EvaluationResultItem(BaseModel):
    """单条评测用例的执行结果 DTO。"""

    id: UUID                                     # 结果记录 ID
    case_id: UUID                                # 对应的用例定义 ID
    case_name: str = ""                          # 用例名称（来自 JOIN EvaluationCase）
    passed: bool = False                         # 是否通过该用例
    verdict: str = ""                            # 判定结论标签（如 pass / fail / partial）
    score: float = 0.0                           # 量化得分（如 0.0 ~ 1.0）
    details: dict = Field(default_factory=dict)  # 详细评分维度或断言检查项
    error_message: str | None = None             # 若执行报错，记录错误信息


class EvaluationDetailResponse(EvaluationRunItem):
    """评测详情 DTO：通过继承复用 EvaluationRunItem 全部字段，并附加逐用例结果列表。"""

    results: list[EvaluationResultItem] = Field(default_factory=list)  # 按用例顺序排列的详细结果


class EvaluationSearchRequest(BaseModel):
    """评测历史查询条件 DTO。"""

    suite_id: UUID | None = None  # 可选：按评测套件过滤
    status: str | None = Field(default=None, description="pending | running | completed | failed")  # 可选：按状态过滤
    limit: int = Field(default=20, ge=1, le=100)  # 分页条数上限（默认 20，最大 100，防止全表扫描）


class EvaluationRunRequest(BaseModel):
    """触发一次评测的请求 DTO。"""

    suite_id: str = Field(
        default="default",
        description="套件 ID；传 'default' 会用内置示例套件（首次自动入库）",
    )  # 接收 UUID 字符串或别名（如 "default"），降低前端首次使用门槛


# 注册 POST /api/v1/evaluations/search
@router.post("/search", response_model=list[EvaluationRunItem])
async def search_evaluations(
    body: EvaluationSearchRequest,  # 筛选条件请求体
    session: Annotated[AsyncSession, Depends(get_session)],  # 异步数据库会话
) -> list[EvaluationRunItem]:
    """查询历史评测运行（按创建时间倒序）。"""
    # 构造基础查询：按创建时间倒序取最近 limit 条
    stmt = select(EvaluationRun).order_by(EvaluationRun.created_at.desc()).limit(body.limit)
    # 按需叠加 suite_id 过滤条件
    if body.suite_id is not None:
        stmt = stmt.where(EvaluationRun.suite_id == body.suite_id)
    # 按需叠加 status 过滤条件，转为枚举确保值合法
    if body.status:
        stmt = stmt.where(EvaluationRun.status == EvaluationRunStatus(body.status))

    # 执行查询并提取所有 EvaluationRun 实体
    runs = list((await session.execute(stmt)).scalars().all())
    # 性能优化（消除 N+1 查询）：收集去重后的 suite_id 集合，一次性批量查出所有套件名称映射
    suite_names = await _suite_names(session, {run.suite_id for run in runs})
    # 将每条运行记录与对应的套件名拼装成响应 DTO
    return [_to_item(run, suite_names) for run in runs]


# 注册 POST /api/v1/evaluations/run
@router.post("/run", response_model=EvaluationRunItem | None)
async def trigger_evaluation(
    body: EvaluationRunRequest,  # 指定要运行的评测套件
    session: Annotated[AsyncSession, Depends(get_session)],  # 异步数据库会话
) -> EvaluationRunItem | None:
    """
    触发一次评测执行（异步入队模式）。

    注意返回值是一条"占位记录"：真正的 EvaluationRun 由 Worker 消费消息后创建并执行，
    这里返回的是**已入队**的即时反馈，前端据此提示用户并轮询 /search 查看最新进度。
    如果 suite_id 是 "default"（内置套件尚未入库），suite 为 None，使用全零占位 UUID 返回。
    """
    # 尝试按 UUID 查找已入库的套件；若传入 "default" 等别名则返回 None（交由 Worker 首次自动建套件）
    suite = await _find_suite(session, body.suite_id)

    # 写入 OutboxMessage：将"执行评测"请求持久化，由 Outbox Relay 异步转发给 Celery Worker
    session.add(
        OutboxMessage(
            topic="evaluation.run.requested",  # 评测触发主题
            key=body.suite_id,                 # 路由/追踪键
            payload={"suite_id": str(suite.id) if suite else "default"},  # 若查到真实套件传其 UUID，否则传 "default"
        )
    )
    # 提交事务，确保发件箱消息安全落库
    await session.commit()

    # 构造一条内存中的占位 EvaluationRunItem 返回给前端（不写入数据库表），让 UI 立即感知已入队
    return _to_item(
        EvaluationRun(
            id=UUID(int=0),                                # 全零 UUID 占位，真实 ID 将由 Worker 创建时生成
            suite_id=suite.id if suite else UUID(int=0),   # 已知套件用真实 ID，否则用全零占位
            graph_version="queued",                        # 标记当前处于排队状态
            prompt_version="queued",                       # 标记当前处于排队状态
            status=EvaluationRunStatus.PENDING,            # 初始状态设为 PENDING
            summary={"queued": True},                      # 附带 queued 标记供前端区分占位记录与真实记录
        ),
        {suite.id: suite.name} if suite else {},           # 若套件已存在则顺带填充套件名称
    )


# 注册 POST /api/v1/evaluations/{eval_run_id}/results
@router.post("/{eval_run_id}/results", response_model=EvaluationDetailResponse)
async def get_evaluation(
    eval_run_id: UUID,  # 目标评测运行的 UUID
    session: Annotated[AsyncSession, Depends(get_session)],  # 异步数据库会话
) -> EvaluationDetailResponse:
    """查看某次评测的逐用例结果（包含用例名、通过与否、得分与详细检查项）。"""
    # 先按主键查询评测运行主记录
    run = await session.get(EvaluationRun, eval_run_id)
    # 不存在则返回 404 Not Found
    if run is None:
        raise HTTPException(status_code=404, detail="评测运行不存在")

    # 通过 SQL INNER JOIN 一次性查出每条 EvaluationResult 及其对应的 EvaluationCase 元数据，
    # 并按用例定义的 order 字段排序，保证展示顺序与套件定义一致且避免逐条查用例表的 N+1 问题
    rows = list(
        (
            await session.execute(
                select(EvaluationResult, EvaluationCase)
                .join(EvaluationCase, EvaluationCase.id == EvaluationResult.case_id)
                .where(EvaluationResult.eval_run_id == eval_run_id)
                .order_by(EvaluationCase.order)
            )
        ).all()
    )

    # 复用批量查套件名函数获取当前运行的套件名称
    suite_names = await _suite_names(session, {run.suite_id})
    # 先转成基础运行摘要 DTO
    item = _to_item(run, suite_names)
    # 展开基础摘要字段（model_dump()）并组装逐用例结果列表，构造完整的详情响应
    return EvaluationDetailResponse(
        **item.model_dump(),
        results=[
            EvaluationResultItem(
                id=result.id,                        # 结果 ID
                case_id=result.case_id,              # 用例 ID
                case_name=case.name,                 # 来自 JOIN 的用例可读名称
                passed=result.passed,                # 是否通过
                verdict=result.verdict,              # 结论标签
                score=result.score,                  # 分数
                details=result.details or {},        # 详情 JSON 为空时兜底空字典
                error_message=result.error_message,  # 错误信息（正常时为 None）
            )
            for result, case in rows  # 解包每一行 (EvaluationResult, EvaluationCase) 元组
        ],
    )


# ── 内部辅助函数 ────────────────────────────────────────────────


async def _suite_names(session: AsyncSession, suite_ids: set[UUID]) -> dict[UUID, str]:
    """批量查询套件名称映射（{suite_id: suite_name}），避免列表页每行发一次 SQL（消除 N+1 查询）。"""
    # 空集合直接短路返回，避免生成无意义的 `WHERE id IN ()` SQL 查询
    if not suite_ids:
        return {}
    # 只投影 id 和 name 两列（窄查询，减少网络传输与内存开销），用 IN 子句一次拉回
    rows = (
        await session.execute(
            select(EvaluationSuite.id, EvaluationSuite.name).where(
                EvaluationSuite.id.in_(suite_ids)
            )
        )
    ).all()
    # 将查询结果转换为 O(1) 查找的字典映射
    return {row[0]: row[1] for row in rows}


async def _find_suite(session: AsyncSession, suite_id: str) -> EvaluationSuite | None:
    """
    按 UUID 查找套件；若传入非 UUID 别名则返回 None。

    设计意图：允许前端传 "default" / "sample" 等可读别名触发默认评测，
    无需强制前端先调接口查出数据库里的 UUID。
    """
    try:
        # 尝试把字符串解析为合法 UUID
        uid = UUID(suite_id)
    except (ValueError, AttributeError):
        # 不是合法 UUID（例如 "default"），视为别名直接返回 None，交给下游 Worker 解析
        return None
    # 按主键查询真实评测套件记录
    return await session.get(EvaluationSuite, uid)


def _to_item(run: EvaluationRun, suite_names: dict[UUID, str]) -> EvaluationRunItem:
    """将 ORM 实体 EvaluationRun 映射为响应 DTO EvaluationRunItem。"""
    # 兼容处理状态字段：无论 ORM 返回 Enum 实例还是原始字符串都能安全取到字符串值
    status = run.status.value if hasattr(run.status, "value") else str(run.status)
    return EvaluationRunItem(
        id=run.id,                                     # 运行 ID
        suite_id=run.suite_id,                         # 套件 ID
        suite_name=suite_names.get(run.suite_id, ""),  # 从批量查询字典 O(1) 补齐套件名，缺失则兜底空串
        graph_version=run.graph_version or "",         # 空值兜底空串，符合响应模型 str 约束
        prompt_version=run.prompt_version or "",       # 空值兜底空串
        status=status,                                 # 状态字符串
        summary=run.summary or {},                     # 汇总信息兜底空字典
        created_at=run.created_at,                     # 创建时间
        started_at=run.started_at,                     # 开始时间
        completed_at=run.completed_at,                 # 完成时间
    )
