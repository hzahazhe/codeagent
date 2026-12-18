"""
记忆 API 路由 ──────────────────────────────────────────────

对应设计文档 §22.5（记忆）。提供长期记忆（Long-term Memory）的只读查询与用户显式反馈接口。

接口清单：
- GET  /api/v1/memories                 列出正式生效的记忆（支持按 scope_type / repository_id 过滤）
- GET  /api/v1/memories/{memory_id}     获取单条记忆详情
- POST /api/v1/memories/{memory_id}/feedback  提交点赞/点踩反馈（§34.4 显式反馈信号）

校招面试设计亮点（安全与架构边界）：
1. 为什么不直接开放 POST/PATCH/DELETE 裸写记忆？
   长期记忆会注入到后续 Agent 的上下文中，如果允许随意裸写，极易引入"记忆投毒"或错误事实污染。
   因此写记忆必须统一走 `MemoryPromoter` 的受控晋升校验链（见 `memory/retrieval.py`），
   API 层只开放只读查询和反馈信号采集。
2. 显式反馈闭环（RLHF/自我进化思路）：
   点赞/点踩更新正负反馈计数，为后续记忆权重衰减、降级或触发人工复审提供数据依据。
"""

# 启用 PEP 563 延迟求值类型注解
from __future__ import annotations

# datetime 用于创建时间字段的类型注解
from datetime import datetime
# UUID 用于记忆 ID 与仓库 ID 的强类型校验
from uuid import UUID

# APIRouter 组织路由；Depends 依赖注入；HTTPException 返回错误状态码；Query 声明查询参数约束
from fastapi import APIRouter, Depends, HTTPException, Query
# BaseModel 定义 Pydantic v2 请求/响应 DTO；Field 声明字段约束与可变默认值工厂
from pydantic import BaseModel, Field
# Memory 是长期记忆 ORM 表模型；MemoryStatus 表示记忆生命周期状态（如 ACTIVE / ARCHIVED / CANDIDATE）
from repoforge_core.memory.orm_models import Memory, MemoryStatus
# get_session 注入请求级 SQLAlchemy 异步数据库会话
from repoforge_core.shared.infrastructure.database import get_session
# select 构造 SQLAlchemy 2.0 风格查询
from sqlalchemy import select
# AsyncSession 异步会话类型
from sqlalchemy.ext.asyncio import AsyncSession

# 创建记忆子路由器，统一挂载在 /api/v1/memories 前缀下
router = APIRouter(prefix="/api/v1/memories", tags=["memories"])


class MemoryResponse(BaseModel):
    """长期记忆响应 DTO，直接从 ORM 对象属性转换而来。"""

    id: UUID                           # 记忆唯一主键
    scope_type: str                    # 作用域级别（如 global 全局 / repository 仓库级 / user 用户级）
    memory_type: str                   # 记忆类型（如事实、规范、踩坑经验、偏好等）
    title: str                         # 记忆标题（便于快速浏览和检索展示）
    content: str                       # 记忆正文内容
    confidence: float                  # 置信度（0~1，反映该记忆经过证据验证的可信程度）
    importance: float                  # 重要性评分（列表页默认按此字段倒序展示）
    evidence_count: int                # 支撑该记忆的证据/命中次数
    tags: list[str] = Field(default_factory=list)  # 使用 default_factory=list 避免可变默认值共享陷阱
    created_at: datetime | None = None  # 创建时间

    # Pydantic v2 配置（替代 v1 的 orm_mode = True）：
    # 允许直接通过 MemoryResponse.model_validate(orm_obj) 读取 ORM 实例的属性，无需手动拼 dict
    model_config = {"from_attributes": True}


class MemoryFeedbackRequest(BaseModel):
    """记忆反馈请求 DTO（§34.4 显式反馈：点赞 positive / 点踩 negative）。"""

    # 声明反馈方向字段：在 Pydantic BaseModel 请求体中必须使用 Field(...)，绝不能混用 FastAPI 的 Query(...)
    feedback: str = Field(..., description="positive | negative")


# 注册 GET /api/v1/memories
@router.get("", response_model=list[MemoryResponse])
async def list_memories(
    scope_type: str | None = None,                    # 可选查询参数：按作用域过滤
    repository_id: UUID | None = None,                # 可选查询参数：按所属仓库 UUID 过滤
    limit: int = Query(50, le=200),                   # 返回条数上限，默认 50，最大 200 防止拖垮接口
    session: AsyncSession = Depends(get_session),     # 依赖注入异步数据库会话
) -> list[MemoryResponse]:
    """列出正式生效的长期记忆（§22.5 GET /memories）。"""
    # 只查询 ACTIVE（已晋升生效）的记忆，屏蔽尚在候选池或已废弃的历史记忆
    stmt = select(Memory).where(Memory.status == MemoryStatus.ACTIVE)
    # 若前端传入了 scope_type，则叠加作用域过滤条件
    if scope_type:
        stmt = stmt.where(Memory.scope_type == scope_type)
    # 若前端传入了 repository_id，则叠加仓库过滤条件
    if repository_id:
        stmt = stmt.where(Memory.repository_id == repository_id)
    # 按 importance 重要性降序排序并截断条数，确保高价值记忆优先展示
    stmt = stmt.order_by(Memory.importance.desc()).limit(limit)

    # 执行异步查询
    result = await session.execute(stmt)
    # 提取全部 ORM 实体列表
    memories = result.scalars().all()
    # 借助 from_attributes=True 将每个 ORM 对象批量校验并序列化为 MemoryResponse
    return [MemoryResponse.model_validate(m) for m in memories]


# 注册 GET /api/v1/memories/{memory_id}
@router.get("/{memory_id}", response_model=MemoryResponse)
async def get_memory(
    memory_id: UUID,                                  # 路径参数：目标记忆 UUID
    session: AsyncSession = Depends(get_session),     # 注入异步数据库会话
) -> MemoryResponse:
    """获取单条生效记忆的详情（§22.5 GET /memories/{memory_id}）。"""
    # 按主键查记忆记录
    memory = await session.get(Memory, memory_id)
    # 记录不存在或已非 ACTIVE 状态时，统一返回 404（不向外部泄露已下线/候选记忆的存在性）
    if memory is None or memory.status != MemoryStatus.ACTIVE:
        raise HTTPException(status_code=404, detail="记忆不存在")
    # 校验并序列化为响应 DTO
    return MemoryResponse.model_validate(memory)


# 注册 POST /api/v1/memories/{memory_id}/feedback；使用 202 Accepted 表示反馈信号已受理
@router.post("/{memory_id}/feedback", status_code=202)
async def feedback_memory(
    memory_id: UUID,                                  # 路径参数：被反馈的记忆 ID
    body: MemoryFeedbackRequest,                      # 请求体：包含 positive 或 negative
    session: AsyncSession = Depends(get_session),     # 注入异步数据库会话
) -> dict[str, str]:
    """
    记录记忆反馈（§22.5 POST /memories/{memory_id}/feedback）。

    点赞/点踩会累加正负反馈计数，同时构成系统自我进化的显式反馈信号（§34.4）。
    当负面反馈累积达到阈值时，后台任务可触发记忆复审或降权。
    """
    # 按主键查找目标记忆
    memory = await session.get(Memory, memory_id)
    # 记忆不存在则返回 404 Not Found
    if memory is None:
        raise HTTPException(status_code=404, detail="记忆不存在")

    # 根据反馈类型递增对应的计数器
    if body.feedback == "positive":
        memory.positive_feedback += 1
    elif body.feedback == "negative":
        memory.negative_feedback += 1
    else:
        # 语义校验失败返回 422 Unprocessable Entity（与 FastAPI 参数校验失败状态码风格一致）
        raise HTTPException(status_code=422, detail="feedback 必须是 positive 或 negative")

    # 提交数据库事务持久化计数变更
    await session.commit()
    # 返回确认信息，便于前端提示反馈已记录
    return {"status": "recorded", "feedback": body.feedback}
