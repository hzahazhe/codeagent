"""
审批 API 路由 ────────────────────────────────────────────────

审批是 RepoForge 的"人机边界"（Human-in-the-Loop）：Agent 只能"提议"，人才能"授权"。

接口：
- POST /api/v1/approvals/search          查询审批列表（前端审批页）
- POST /api/v1/approvals/{id}/decision   批准 / 拒绝

校招面试重点：
1. 为什么用 POST /search 而不是 GET /approvals？
   因为查询条件未来可能包含复杂嵌套结构（如多状态列表、时间区间、风险等级集合），
   POST 传 JSON Body 比拼 URL query string 更清晰、无长度限制，也是企业级 API 的常见惯例。
2. 为什么**拒绝和批准走同一条路径**？
   两者都是"记录决定 + 同事务写 Outbox 投递 resume 消息"，只是 payload 里的 approved 布尔值不同。
   这样 Worker 一定能收到"被拒绝"的信号从而正常结束或回退图执行，避免 Run 永远卡死在 waiting_approval。
3. 为什么用 Transactional Outbox（事务性发件箱）而不是直接发 Celery/MQ？
   防止"数据库改了状态但 MQ 发送失败"或"MQ 发了但数据库回滚"的双写不一致问题，保证最终一致性。
"""

# 启用 PEP 563 延迟求值类型注解
from __future__ import annotations

# UTC 时区对象与 datetime 类型：服务端统一用带时区的 UTC 时间落库，避免跨时区歧义
from datetime import UTC, datetime
# Annotated 配合 FastAPI Depends 声明依赖注入，是 FastAPI 现代推荐写法（类型检查更友好）
from typing import Annotated
# UUID 类型：FastAPI 会自动校验路径参数和请求体中的 UUID 格式，不合法直接返回 422
from uuid import UUID

# APIRouter 组织路由；Depends 实现依赖注入；HTTPException 抛出标准 HTTP 状态码错误
from fastapi import APIRouter, Depends, HTTPException
# BaseModel 定义 DTO；Field 用于声明默认值工厂、数值边界校验与文档说明
from pydantic import BaseModel, Field
# 导入领域 ORM 模型与状态枚举：Approval（审批单）、OutboxMessage（事务发件箱）、Run（运行实例）
from repoforge_core.runs.orm_models import (
    Approval,
    ApprovalStatus,
    OutboxMessage,
    Run,
    RunStatus,
)
# get_session 是数据库会话依赖生成器，保证每个 HTTP 请求拥有独立的异步会话并在结束时正确关闭
from repoforge_core.shared.infrastructure.database import get_session
# SQLAlchemy 2.0 风格的查询构造器 select
from sqlalchemy import select
# AsyncSession 是 SQLAlchemy 异步数据库会话类型注解
from sqlalchemy.ext.asyncio import AsyncSession

# 创建审批子路由，统一前缀 /api/v1/approvals
router = APIRouter(prefix="/api/v1/approvals", tags=["approvals"])


class ApprovalItem(BaseModel):
    """
    审批项响应 DTO（对齐前端 Approval 类型）。

    files 来自 scope_json["files"]——显式展示"哪些文件会被修改"，
    让审批人在点击批准/拒绝前清楚看到变更影响范围。
    """

    id: UUID                                         # 审批记录唯一 ID
    run_id: UUID                                     # 所属 Agent Run 的 ID（用于跳转回运行详情）
    action: str                                      # 待审批的高危动作描述（如写入补丁、执行命令）
    # 使用 default_factory=list 而不是 = []，防止可变默认参数在多个实例间共享状态
    files: list[str] = Field(default_factory=list)   # 本次操作涉及修改的文件路径列表
    risk_level: str = "medium"                       # 风险等级（如 low / medium / high）
    reason: str = ""                                 # 审批原因（未决时展示摘要，已决时展示审批意见）
    status: str = "pending"                          # 当前状态（pending / approved / rejected）
    created_at: datetime | None = None               # 审批创建时间


class ApprovalSearchRequest(BaseModel):
    """审批查询条件 DTO。"""

    run_id: UUID | None = None  # 可选：按指定 Run 过滤审批单
    status: str | None = Field(default=None, description="pending | approved | rejected")  # 可选：按状态过滤
    # 限制单次最多查 200 条（ge=1, le=200），防止恶意传超大 limit 拖垮数据库内存
    limit: int = Field(default=50, ge=1, le=200)


class ApprovalDecisionRequest(BaseModel):
    """提交审批决定的请求 DTO。"""

    decision: str = Field(..., description="approve | reject")  # 必填（...）：批准或拒绝
    reason: str = ""                                            # 审批人填写的附言或拒绝理由（可选）
    decided_by: str = "local-user"                              # 审批人标识（MVP 默认本地用户，接入鉴权后从 Token 取）


# 注册 POST /api/v1/approvals/search，返回 ApprovalItem 列表
@router.post("/search", response_model=list[ApprovalItem])
async def search_approvals(
    body: ApprovalSearchRequest,  # FastAPI 自动解析并校验 JSON 请求体
    session: Annotated[AsyncSession, Depends(get_session)],  # 依赖注入当前请求的异步数据库会话
) -> list[ApprovalItem]:
    """查询审批列表（默认按创建时间倒序，最新待审批排在最前）。"""
    # 构造基础 SQL 查询：按创建时间降序排列并加上 limit 保护
    stmt = select(Approval).order_by(Approval.created_at.desc()).limit(body.limit)
    # 动态拼接可选条件：若传入 run_id，则只查该 Run 关联的审批记录
    if body.run_id is not None:
        stmt = stmt.where(Approval.run_id == body.run_id)
    # 动态拼接可选条件：若传入 status 字符串，转成 ApprovalStatus 枚举后精准过滤
    if body.status:
        try:  # 防御性校验：非法状态字符串（如 "invalid"）返回 400 Bad Request，避免未捕获 ValueError 炸出 500
            status_enum = ApprovalStatus(body.status.strip().lower())
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"非法审批状态: {body.status}（合法值: pending / approved / rejected）",
            ) from exc
        stmt = stmt.where(Approval.status == status_enum)

    # 异步执行 SQL 查询
    result = await session.execute(stmt)
    # scalars().all() 提取 ORM 实体列表，并通过 _to_item 映射为前端所需的响应 DTO
    return [_to_item(a) for a in result.scalars().all()]


# 注册 POST /api/v1/approvals/{approval_id}/decision
@router.post("/{approval_id}/decision", response_model=ApprovalItem)
async def decide_approval(
    approval_id: UUID,  # 路径参数：目标审批单 UUID
    body: ApprovalDecisionRequest,  # 请求体：决定内容与审批人信息
    session: Annotated[AsyncSession, Depends(get_session)],  # 注入异步数据库会话
) -> ApprovalItem:
    """
    批准或拒绝一次审批。

    核心流程（事务原子性保障）：
    1. 校验审批存在且仍为 pending（状态机守卫 + 防重复提交）
    2. 写入审批决定（谁、何时、为什么）
    3. 同事务写入 OutboxMessage → 后台 Relay 投递到 Celery → Worker 唤醒 LangGraph 图继续执行

    边界条件保护：只有关联的 Run 仍处在 waiting_approval 时才投递 resume 消息，
    否则可能出现"Run 已经超时/取消/失败，却又被一条延迟审批重新唤醒"的脏状态。
    """
    # 按主键查询审批记录（session.get 优先命中会话级一级缓存，主键查询语义清晰）
    approval = await session.get(Approval, approval_id)
    # 审批单不存在，返回 404 Not Found
    if approval is None:
        raise HTTPException(status_code=404, detail="审批不存在")

    # 状态机校验：仅允许处理 PENDING 状态的审批；已处理过则返回 409 Conflict（资源状态冲突）
    if approval.status != ApprovalStatus.PENDING:
        raise HTTPException(
            status_code=409, detail=f"该审批已处理（当前状态 {approval.status.value}）"
        )

    # 审批有效期校验（对齐 approvals/domain.py 的 is_expired 规则）：超时未决的审批自动落为 EXPIRED 并拒绝放行
    now = datetime.now(UTC)
    if approval.expires_at is not None and now > approval.expires_at:
        approval.status = ApprovalStatus.EXPIRED
        await session.commit()
        raise HTTPException(status_code=409, detail="该审批已过期，无法再批准或拒绝")

    # 对用户输入做标准化（转小写、去首尾空白），提升接口容错性
    decision = body.decision.lower().strip()
    # 严格校验枚举值，非法输入返回 400 Bad Request
    if decision not in {"approve", "reject"}:
        raise HTTPException(status_code=400, detail="decision 只能是 approve 或 reject")

    # 转换为布尔值，后续状态赋值和 Outbox payload 共用
    approved = decision == "approve"
    # 更新审批状态为已批准或已拒绝
    approval.status = ApprovalStatus.APPROVED if approved else ApprovalStatus.REJECTED
    # 记录审批操作人，满足安全审计溯源要求
    approval.decided_by = body.decided_by
    # 记录审批理由
    approval.decision_reason = body.reason
    # 记录带 UTC 时区的决策时间戳
    approval.decided_at = now

    # 查询该审批关联的 Run 记录，用于检查 Run 当前是否真的在等待审批
    run = await session.get(Run, approval.run_id)
    # 仅当 Run 存在且状态为 WAITING_APPROVAL 时才发出唤醒消息，防止唤醒已终结的 Run
    if run is not None and _status_value(run.status) == RunStatus.WAITING_APPROVAL.value:
        # 在同一个数据库事务中写入 OutboxMessage（Transactional Outbox 模式）：
        # 与上面的 approval 状态更新同成功、同回滚，彻底杜绝"状态已改但消息丢失"
        session.add(
            OutboxMessage(
                topic="agent.run.resume",  # 主题名：告诉 Relay 将此消息路由给 Worker 的恢复任务
                key=str(approval.run_id),  # 分区键/幂等关联键：同一 Run 的消息按 run_id 聚合
                payload={
                    "run_id": str(approval.run_id),  # 要恢复执行的 Run ID
                    # 无论批准还是拒绝都携带明确 decision，让 LangGraph 中断节点据此分支处理
                    "decision": {"approved": approved, "reason": body.reason},
                },
            )
        )

    # 原子提交事务：审批记录更新 + Outbox 消息写入一次性落盘
    await session.commit()
    # 刷新 ORM 对象，确保读取到数据库侧可能更新的字段后再序列化返回
    await session.refresh(approval)
    # 映射为响应 DTO 返回给前端
    return _to_item(approval)


def _to_item(approval: Approval) -> ApprovalItem:
    """将数据库 ORM 模型 Approval 转换为接口响应 DTO ApprovalItem。"""
    # scope_json 可能为 None，用 `or {}` 兜底防止后续访问抛异常
    scope = approval.scope_json or {}
    # 防御性类型检查：确认 scope 是 dict 后再取 "files" 字段，避免脏 JSON 数据导致 AttributeError
    files = scope.get("files") if isinstance(scope, dict) else None
    return ApprovalItem(
        id=approval.id,                                     # 审批 ID
        run_id=approval.run_id,                             # 关联 Run ID
        action=approval.action_description,                 # 动作描述映射为前端约定的 action 字段
        files=[str(f) for f in (files or [])],              # 统一转为字符串列表，确保序列化安全
        risk_level=approval.risk_level,                     # 风险等级
        # 审批完成后优先展示审批人填写的 decision_reason；未审批时回退展示 scope 中的变更摘要 summary
        reason=approval.decision_reason
        or (scope.get("summary", "") if isinstance(scope, dict) else ""),
        status=approval.status.value,                       # 枚举转字符串值
        created_at=approval.created_at,                     # 创建时间
    )


def _status_value(status: object) -> str:
    """兼容提取枚举或字符串的状态值（防止 ORM/测试替身返回原始 str 时调用 .value 报错）。"""
    # 若是 Enum 实例则取 .value，否则直接转 str
    return status.value if hasattr(status, "value") else str(status)
