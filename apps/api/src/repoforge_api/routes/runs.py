"""
Run API 路由（含 SSE 事件流）────────────────────────────────

处理的都是"运行期"的事：

- GET  /runs/{id}                 运行快照（状态、用量、错误）
- GET  /runs/{id}/events          SSE 实时事件流（支持断线补读）
- POST /runs/{id}/approve         批准/拒绝计划（human-in-the-loop）
- POST /runs/{id}/cancel          请求取消（协作式）
- GET  /runs/{id}/artifacts       产物列表（计划、diff、测试报告…）

SSE 协议要点：
- 事件格式 `id: <seq>\\nevent: <type>\\ndata: <json>\\n\\n`
- 心跳 `: heartbeat` 每 15 秒（防代理超时断开）
- 断线重连带 `Last-Event-ID`，服务端从 seq 之后补读

为什么用"轮询数据库"而不是"直接订阅 Redis"？
- 轮询天然支持"补读历史"，实现简单、无额外连接管理；
- 单机规模下 1 秒一次查询完全够用；
- Redis Pub/Sub 留作后续优化点（worker 已经在发布，接上即可）。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from repoforge_core.runs.domain import RunStateMachine
from repoforge_core.runs.orm_models import (
    Approval,
    ApprovalStatus,
    Artifact,
    OutboxMessage,
    Run,
    RunEvent,
    RunStatus,
)
from repoforge_core.shared.infrastructure.database import AsyncSessionLocal, get_session
from repoforge_core.shared.infrastructure.settings import settings
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/api/v1/runs", tags=["runs"])

POLL_INTERVAL_SECONDS = 1.0
HEARTBEAT_EVERY_SECONDS = 15.0


# ═════════════════════════════════════════════════════════════════
# DTO
# ═════════════════════════════════════════════════════════════════


class RunDetailResponse(BaseModel):
    """
    运行详情。

    注意 created_at 的类型必须是 datetime 而不是 str：
    直接用 str 会让 `model_validate(orm_object)` 在运行时抛校验错误
    （datetime 不是 str），这是一个很容易忽略的坑。
    """

    id: UUID
    task_id: UUID
    status: str
    graph_key: str
    graph_version: str
    mode: str
    langgraph_thread_id: str = ""
    budgets: dict = Field(default_factory=dict)
    usage: dict = Field(default_factory=dict)
    error_message: str | None = None
    cancel_requested_at: datetime | None = None
    created_at: datetime | None = None

    model_config = {"from_attributes": True}


class ApprovalRequest(BaseModel):
    """审批请求。"""

    approved: bool = Field(..., description="true=批准，false=拒绝")
    reason: str = Field(default="", description="拒绝理由（可选）")
    decided_by: str = Field(default="local-user", description="审批人标识")


class ArtifactSummary(BaseModel):
    """产物摘要（不含正文）。"""

    id: UUID                                          # 产物唯一 ID
    artifact_type: str                                # 产物类型（如 diff、report、log）
    uri: str                                          # 产物存储路径或资源标识符
    size_bytes: int = 0                               # 文件字节大小，默认为 0
    sha256: str = ""                                  # 内容 SHA-256 哈希校验值，默认为空字符串

    model_config = {"from_attributes": True}          # 支持直接从 ORM 对象转换


class ArtifactContent(BaseModel):
    """产物正文（用于前端展示 diff / 报告）。"""

    artifact_type: str                                # 产物类型
    content: str                                      # 产物文本内容
    truncated: bool = False                           # 标记内容是否因过长被截断，默认 False


class RunListResponse(BaseModel):
    """运行列表（前端 runs 页使用）。"""

    items: list[RunDetailResponse]                    # 当前页的运行详情对象列表
    total: int                                        # 符合过滤条件的总记录数（用于前端分页计算）


class RunTraceResponse(BaseModel):
    """结构化执行链路 Trace（基于 run_events 事件溯源聚合）。"""

    run_id: UUID
    status: str
    total_events: int
    total_tokens: int
    node_spans: list[dict] = Field(default_factory=list)
    tool_summary: dict = Field(default_factory=dict)
    governance: dict = Field(default_factory=dict)


# ═════════════════════════════════════════════════════════════════
# 列表
# ═════════════════════════════════════════════════════════════════

# 注册 GET 路由，路径为 "/api/v1/runs"（因为拼接了 router 的 prefix），指定响应模型为 RunListResponse
@router.get("", response_model=RunListResponse)
async def list_runs(
    # 依赖注入：通过 get_session 获取异步数据库会话 AsyncSession
    session: Annotated[AsyncSession, Depends(get_session)],
    # URL 查询参数：按 task_id 过滤，可选，默认 None
    task_id: UUID | None = Query(default=None, description="按任务过滤"),
    # URL 查询参数：按运行状态字符串过滤，可选，默认 None
    status: str | None = Query(default=None, description="按状态过滤"),
    # URL 查询参数：限制返回条数，默认 50 条，校验范围 1 到 200 之间
    limit: int = Query(default=50, ge=1, le=200),
) -> RunListResponse:
    """运行列表（按创建时间倒序）。"""
    # 局部导入 SQLAlchemy 的 SQL 函数生成工具（用于生成 COUNT 聚合函数）
    from sqlalchemy import func

    # 构建主查询：查询 Run 表，按创建时间倒序排列，并限制最大返回条数为 limit
    stmt = select(Run).order_by(Run.created_at.desc()).limit(limit)
    # 构建计数查询：生成 SELECT count(*) FROM runs，用于获取符合条件的总条数（不受 limit 限制）
    count_stmt = select(func.count()).select_from(Run)

    # 如果传入了 task_id，同时给主查询和计数查询追加 WHERE task_id = :task_id 条件
    if task_id is not None:
        stmt = stmt.where(Run.task_id == task_id)
        count_stmt = count_stmt.where(Run.task_id == task_id)

    # 如果传入了非空的 status，将其转换为 RunStatus 枚举，并同时追加到两个查询的 WHERE 条件中
    if status:
        stmt = stmt.where(Run.status == RunStatus(status))
        count_stmt = count_stmt.where(Run.status == RunStatus(status))

    # 异步执行主查询，获取结果游标
    result = await session.execute(stmt)
    # 异步执行计数查询，提取标量值（单行单列）；若结果为 None 则兜底为 0
    total = (await session.execute(count_stmt)).scalar() or 0

    # 将 ORM 实例列表逐一校验转换为 RunDetailResponse，组装为 RunListResponse 返回
    #.scalars()把结果转成“标量结果”，也就是只要每行的第一个值；如果查的是 select(Run)，就会得到 Run 对象
    #.all（）把所有结果取出来，变成列表
    return RunListResponse(
        items=[RunDetailResponse.model_validate(r) for r in result.scalars().all()],
        total=int(total),
    )
# ═════════════════════════════════════════════════════════════════
# 查询
# ═════════════════════════════════════════════════════════════════


# 注册路径参数路由 GET /api/v1/runs/{run_id}
@router.get("/{run_id}", response_model=RunDetailResponse)
async def get_run(
    run_id: UUID,                                              # 自动解析并校验 URL 路径中的 UUID
    session: Annotated[AsyncSession, Depends(get_session)],    # 注入异步数据库会话
) -> RunDetailResponse:
    """获取运行快照（REST）。实时更新请用 SSE。"""
    # 根据主键 run_id 异步查询对应的 Run 记录
    run = await session.get(Run, run_id)
    # 若数据库中不存在该记录，立即中断请求并返回 HTTP 404 状态码及错误提示
    if run is None:
        raise HTTPException(status_code=404, detail="运行不存在")
    # 将查询到的 ORM 对象转换为 Pydantic 响应模型返回
    return RunDetailResponse.model_validate(run)


@router.get("/{run_id}/events")
async def stream_run_events(
    run_id: UUID,                                              # 目标运行的 UUID
    request: Request,                                          # FastAPI Request 对象，用于检测客户端是否断开连接
    # 兼容下划线格式的查询参数 ?last_event_id=42
    last_event_id: int = Query(default=0, alias="last_event_id"),
    # 兼容中划线格式的查询参数 ?last-event-id=42
    last_event_id_dash: int = Query(default=0, alias="last-event-id"),
) -> StreamingResponse:
    """
    SSE 实时事件流。

    前端用法:
        const es = new EventSource(`/api/v1/runs/${runId}/events?last_event_id=42`);
        es.onmessage = e => {
          const {type, payload} = JSON.parse(e.data);
          ...
        };

    两个设计决定，都是为了兼容真实浏览器行为：

    1. **不发送 `event:` 字段**
       浏览器里 `onmessage` 只接收"默认事件"（没有 event: 的帧）。
       如果我们发 `event: node.completed`，前端必须为每种类型
       单独 addEventListener —— 而事件类型是动态的，做不到穷举。
       所以统一用 `data: {"type": ..., "payload": ...}` 信封。

    2. **同时接受两种参数名**
       EventSource 自动重连时不会带自定义参数，
       前端要自己拼 `last_event_id`；而部分客户端用 `last-event-id`。
       两个都收，省得联调时互相猜。
    """

# 取两个参数中的较大值（且不小于 0）作为起始事件序号，实现断线重连时的断点续传
    initial_seq = max(last_event_id, last_event_id_dash, 0)

    # 定义异步生成器函数：每次 yield 的字符串都会作为一段 SSE 数据帧流式推送给浏览器
    async def event_generator() -> AsyncIterator[str]:
        # 记录当前已发送的最大事件序号（游标）
        last_sent = initial_seq

        # ── 第一步：补发历史事件 ──────────────────────
        # 每次查询单独打开短生命周期的数据库会话，用完即释放，避免长连接长期霸占数据库连接池
        async with AsyncSessionLocal() as session:
            # 查询该 run_id 下序号大于 last_sent 的所有历史事件
            history = await _fetch_events(session, run_id, last_sent)
            for evt in history:
                # 发送前检查客户端是否已关闭页面或断开连接；若断开则直接退出生成器
                if await request.is_disconnected():
                    return
                # 更新已发送游标为当前事件的序号
                last_sent = evt.seq
                # 将事件格式化为 SSE 协议帧（data: {...}\n\n）并推送给前端
                yield format_sse(evt.seq, evt.event_type, evt.payload)

        # ── 第二步：持续追新 ──────────────────────────
        # 记录自上次发送数据以来的空闲累计秒数
        idle_seconds = 0.0
        while True:
            # 每次循环开始时检查客户端连接状态
            if await request.is_disconnected():
                return

            # 开启新一轮短会话，查询增量事件与当前运行状态
            async with AsyncSessionLocal() as session:
                # 拉取序号大于 last_sent 的新事件
                new_events = await _fetch_events(session, run_id, last_sent)
                for evt in new_events:
                    if await request.is_disconnected():
                        return
                    # 更新游标
                    last_sent = evt.seq
                    # 有新数据发送，重置空闲计时器
                    idle_seconds = 0.0
                    # 推送增量事件帧
                    yield format_sse(evt.seq, evt.event_type, evt.payload)

                # 终态检查：查询当前 Run 的最新主记录
                run = await session.get(Run, run_id)
                # 如果运行记录被删除或不存在，推送 run.missing 事件并主动结束流
                if run is None:
                    yield format_sse(last_sent, "run.missing", {"run_id": str(run_id)})
                    return
                # 如果运行已进入终态（如成功、失败、已取消），推送 run.closed 事件通知前端关闭 EventSource
                if _is_terminal(run.status):
                    yield format_sse(
                        last_sent,
                        "run.closed",
                        {"status": _status_value(run.status), "error": run.error_message},
                    )
                    return

            # 累加空闲等待时间（每次循环增加 1.0 秒）
            idle_seconds += POLL_INTERVAL_SECONDS
            # 若空闲时间达到或超过 15.0 秒，发送一行以冒号开头的 SSE 注释帧作为心跳保活
            if idle_seconds >= HEARTBEAT_EVERY_SECONDS:
                idle_seconds = 0.0
                yield ": heartbeat\n\n"  # 浏览器 EventSource 会忽略冒号开头的注释，但能刷新网络超时计时

            # 异步休眠 1.0 秒，让出事件循环控制权，避免死循环占满 CPU
            await asyncio.sleep(POLL_INTERVAL_SECONDS)

    # 返回流式响应对象，将异步生成器绑定到 HTTP 响应流
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",          # 标准 SSE MIME 类型
        headers={
            "Cache-Control": "no-cache",         # 禁止浏览器或中间缓存服务器缓存事件流
            "Connection": "keep-alive",          # 声明保持长连接
            "X-Accel-Buffering": "no",           # 禁用 Nginx 的代理响应缓冲，确保每次 yield 立即推向客户端
        },
    )


async def _fetch_events(session: AsyncSession, run_id: UUID, after_seq: int) -> list[RunEvent]:
    """读取 seq > after_seq 的事件（按 seq 升序）。"""
    result = await session.execute(
        select(RunEvent)
        .where(RunEvent.run_id == run_id, RunEvent.seq > after_seq)
        .order_by(RunEvent.seq.asc())
        .limit(200)
    )
    return list(result.scalars().all())


# ═════════════════════════════════════════════════════════════════
# 审批
# ═════════════════════════════════════════════════════════════════

# 注册 POST 路由，默认成功状态码设为 202 (Accepted)，表示请求已被接收并进入异步处理队列，而非同步执行完毕
@router.post("/{run_id}/approve", status_code=202)
async def approve_run(
    run_id: UUID,                                              # URL 路径参数：目标运行 ID
    body: ApprovalRequest,                                     # 请求体 JSON：包含 approved、reason、decided_by
    session: Annotated[AsyncSession, Depends(get_session)],    # 注入异步数据库会话
) -> dict[str, str]:
    # 根据主键查询运行记录
    run = await session.get(Run, run_id)
    # 若记录不存在，抛出 404 Not Found
    if run is None:
        raise HTTPException(status_code=404, detail="运行不存在")

    # 提取当前状态的字符串值（兼容枚举实例与纯字符串）
    status = _status_value(run.status)
    # 校验状态机：只有处于 WAITING_APPROVAL（等待审批）状态的运行才允许审批
    if status != RunStatus.WAITING_APPROVAL.value:
        # 返回 409 Conflict，防止前端重复点击或在错误状态下触发审批
        raise HTTPException(
            status_code=409,
            detail=f"运行当前状态为 {status}，不在等待审批中",
        )

    # 构造传递给下游 LangGraph 节点的审批结果字典
    decision = {"approved": body.approved, "reason": body.reason}
    action_hash = f"{run_id}:plan"  # 与 Worker 审批门使用的确定性去重键保持严格一致
    target_status = ApprovalStatus.APPROVED if body.approved else ApprovalStatus.REJECTED  # 映射为审批终态枚举
    now = datetime.now(UTC)  # 统一记录本次审批裁决的 UTC 时间

    # 优先复用并更新 Worker 在审批门创建的 PENDING 记录，避免 approvals 表出现“一条 PENDING + 一条 APPROVED”重复幽灵记录
    existing_approval = (
        await session.execute(
            select(Approval).where(
                Approval.run_id == run_id,
                Approval.action_hash == action_hash,
            )
        )
    ).scalar_one_or_none()
    if existing_approval is not None:  # 正常主路径：先校验有效期，再原地将 PENDING 记录更新为 APPROVED/REJECTED
        if existing_approval.expires_at is not None and now > existing_approval.expires_at:
            existing_approval.status = ApprovalStatus.EXPIRED
            await session.commit()
            raise HTTPException(status_code=409, detail="该审批已过期，请重新发起运行")
        existing_approval.status = target_status
        existing_approval.decided_by = body.decided_by
        existing_approval.decision_reason = body.reason
        existing_approval.decided_at = now
    else:  # 兼容兜底路径（例如单测直接构造了 WAITING_APPROVAL 的 Run 但未先写 Approval 表）
        session.add(
            Approval(
                run_id=run_id,
                action_hash=action_hash,
                action_description="批准/拒绝修改计划",
                risk_level="write",
                status=target_status,
                requested_by="planning_agent",
                decided_by=body.decided_by,
                decision_reason=body.reason,
                decided_at=now,
            )
        )
    # 往同一个会话中添加一条本地消息表（Outbox）记录
    session.add(
        OutboxMessage(
            topic="agent.run.resume",                          # 消息主题：通知后台恢复运行
            key=str(run_id),                                   # 消息路由键/分区键
            payload={"run_id": str(run_id), "decision": decision}, # 消息载荷：携带 run_id 和审批决定
        )
    )
    # 在同一个数据库事务中原子性提交 Approval 记录和 OutboxMessage 记录
    await session.commit()

    # 返回受理结果字典
    return {"status": "decision_recorded", "run_id": str(run_id), "approved": str(body.approved)}

# 注册恢复运行接口，同样返回 202 Accepted
@router.post("/{run_id}/resume", status_code=202)
async def resume_run(
    run_id: UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, str]:
    """从暂停点恢复（不经过审批，用于“手动暂停后继续”）。"""
    run = await session.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="运行不存在")

    status = _status_value(run.status)
    # 调用状态机判断当前是否已处于终态（如 completed、failed、cancelled）
    if RunStateMachine.is_terminal(RunStatus(status)):
        # 已结束的任务无法恢复，返回 409 状态冲突
        raise HTTPException(status_code=409, detail="运行已结束，无法恢复")

    # 不写 Approval 审计表，直接写入恢复消息到 Outbox 表，reason 标记为 manual_resume
    session.add(
        OutboxMessage(
            topic="agent.run.resume",
            key=str(run_id),
            payload={
                "run_id": str(run_id),
                "decision": {"approved": True, "reason": "manual_resume"},
            },
        )
    )
    # 提交事务落库
    await session.commit()
    return {"status": "resume_requested", "run_id": str(run_id)}


# ═════════════════════════════════════════════════════════════════
# 取消
# ═════════════════════════════════════════════════════════════════

# 注册取消接口，返回 202 Accepted（表示“已收到取消请求”，而非“已成功取消”）
@router.post("/{run_id}/cancel", status_code=202)
async def cancel_run(
    run_id: UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, str]:
    run = await session.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="运行不存在")

    status = _status_value(run.status)
    # 如果运行已经结束，无需也不能取消，抛出 409 Conflict
    if RunStateMachine.is_terminal(RunStatus(status)):
        raise HTTPException(status_code=409, detail="运行已处于终态，无法取消")

    now = datetime.now(UTC)
    # 记录用户请求取消的审计时间戳
    run.cancel_requested_at = now
    # 关键修复：当 Run 处于 QUEUED / WAITING_APPROVAL / PAUSED 时，当前并没有活跃 Worker 在轮询它；
    # 若只打时间戳而不迁移状态，任务会永远卡死在 WAITING_APPROVAL。此时直接推进至终态 CANCELLED 并作废待审单；
    # 若正在 RUNNING，则保持协作式取消，交由活跃 Worker 在下一个安全检查点优雅退出。
    if status in (
        RunStatus.QUEUED.value,
        RunStatus.WAITING_APPROVAL.value,
        RunStatus.PAUSED.value,
    ):
        run.status = RunStatus.CANCELLED
        run.version = int(getattr(run, "version", 1) or 1) + 1
        run.lease_owner = None
        run.lease_expires_at = None
        # 同步将关联的 PENDING 审批单置为 EXPIRED，避免审批列表残留幽灵待办
        pending_approvals = (
            await session.execute(
                select(Approval).where(
                    Approval.run_id == run_id,
                    Approval.status == ApprovalStatus.PENDING,
                )
            )
        ).scalars().all()
        for pending in pending_approvals:
            pending.status = ApprovalStatus.EXPIRED
        await session.commit()
        return {"status": "cancelled", "run_id": str(run_id)}

    # RUNNING 态协作式取消：提交时间戳标记，等待 Worker 在检查点退出
    await session.commit()
    return {"status": "cancellation_requested", "run_id": str(run_id)}
# ═════════════════════════════════════════════════════════════════
# 产物
# ═════════════════════════════════════════════════════════════════


# 获取某次运行生成的所有产物元数据列表（不含文件内容）
@router.get("/{run_id}/artifacts", response_model=list[ArtifactSummary])
async def list_artifacts(
    run_id: UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[ArtifactSummary]:
    """列出该运行产生的所有产物（计划、patch、测试/审查/验证报告）。"""
    # 查询归属于该 run_id 的所有 Artifact 记录，按 artifact_type 字母顺序排列
    result = await session.execute(
        select(Artifact).where(Artifact.run_id == run_id).order_by(Artifact.artifact_type)
    )
    # 将 ORM 对象列表转换为 ArtifactSummary 列表返回
    return [ArtifactSummary.model_validate(a) for a in result.scalars().all()]


# 按产物类型读取单个产物的正文内容
@router.get("/{run_id}/artifacts/{artifact_type}", response_model=ArtifactContent)
async def get_artifact(
    run_id: UUID,                                              # 运行 ID
    artifact_type: str,                                        # 产物类型（如 patch、plan）
    session: Annotated[AsyncSession, Depends(get_session)],
) -> ArtifactContent:
    # 导入标准库路径处理模块
    from pathlib import Path

    # 根据 run_id 和 artifact_type 联合查询最新一条产物记录（UUIDv7 按时间递增，order_by desc + limit 1 杜绝重复行导致 MultipleResultsFound 500）
    result = await session.execute(
        select(Artifact)
        .where(Artifact.run_id == run_id, Artifact.artifact_type == artifact_type)
        .order_by(Artifact.id.desc())
        .limit(1)
    )
    artifact = result.scalar_one_or_none()
    if artifact is None:
        raise HTTPException(status_code=404, detail="产物不存在")

    # 将配置的产物根目录解析为绝对规范路径（消除软链接和相对路径符号）
    root = Path(settings.artifact_root).resolve()
    # 将根目录与数据库中存储的相对路径 uri 拼接，同样解析为绝对规范路径
    path = (root / artifact.uri).resolve()
    try:
        # 路径穿越防护核心：检查解析后的 path 是否仍然是 root 的子路径
        # 如果 artifact.uri 包含 "../../etc/passwd"，path.relative_to(root) 会抛出 ValueError
        #用来把 path 变成相对于 root 的路径。
        path.relative_to(root)
    except ValueError as exc:
        # 捕获越界访问，返回 403 Forbidden
        raise HTTPException(status_code=403, detail="产物路径非法") from exc

    # 检查目标路径在磁盘上是否存在且为一个普通文件（排除目录或损坏的软链接）
    if not path.is_file():
        raise HTTPException(status_code=404, detail="产物文件已丢失")

    # 以 UTF-8 编码读取文件文本；遇到非法字节序列时用  (U+FFFD) 替换，防止抛 UnicodeDecodeError
    content = path.read_text(encoding="utf-8", errors="replace")
    # 设定单次响应最大字符数上限为 200,000（约 200KB 文本），防止超大日志/Diff 撑爆前端内存
    limit = 200_000
    # 判断原始内容长度是否超过了截断阈值
    truncated = len(content) > limit
    # 切片截取前 200,000 个字符并连同截断标记一起返回
    return ArtifactContent(
        artifact_type=artifact_type,
        content=content[:limit],
        truncated=truncated,
    )


# ═════════════════════════════════════════════════════════════════
# 可观测性 Trace（基于 run_events 事件溯源聚合）
# ═════════════════════════════════════════════════════════════════


@router.get("/{run_id}/trace", response_model=RunTraceResponse)
async def get_run_trace(
    run_id: UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RunTraceResponse:
    """聚合还原本次 Run 的节点执行 Spans、工具耗时分布与安全治理命中统计。"""
    run = await session.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="运行不存在")

    result = await session.execute(
        select(RunEvent)
        .where(RunEvent.run_id == run_id)
        .order_by(RunEvent.seq.asc())
        .limit(2000)
    )
    events = list(result.scalars().all())
    trace = build_run_trace(run_id=run_id, status=_status_value(run.status), events=events)
    return RunTraceResponse(**trace)


def build_run_trace(run_id: UUID, status: str, events: list[object]) -> dict:
    """
    从有序的 RunEvent 序列聚合结构化 Trace（纯函数，易于单测与离线分析，对标 LangSmith / OpenTelemetry Trace）。

    汇总三个核心可观测维度：
    - node_spans：各编排节点的起止 seq、执行耗时、迭代轮数、Token 用量与终态
    - tool_summary：工具总调用次数、失败次数及按工具名拆分的频次与累计耗时
    - governance：审批请求数、上下文压缩次数与节省 Token、幂等跳过次数、死循环熔断次数
    """
    open_spans: dict[str, dict] = {}  # 正在执行中尚未闭合的节点 Span 索引：node_name -> span_dict
    node_spans: list[dict] = []  # 按节点启动顺序排列的完整 Span 时间线
    tools_by_name: dict[str, dict[str, int]] = {}  # 按工具名归组的调用统计桶
    total_tool_calls = 0  # 全局工具调用总次数
    failed_tool_calls = 0  # 全局工具失败总次数
    total_tokens = 0  # 本次 Run 全部节点累计消耗的 Token 总数
    # Harness 治理护栏指标汇总（直接展示防失控能力：压缩省了多少 Token、拦了多少死循环与重复写）
    governance = {
        "approvals_requested": 0,  # 触发审批门次数
        "context_compactions": 0,  # 触发上下文窗口压缩次数
        "compacted_tokens_saved": 0,  # 上下文压缩累计节省的估算 Token 数
        "idempotent_skips": 0,  # 写工具幂等缓存命中跳过次数
        "loop_detections": 0,  # 重复调用死循环熔断次数
    }

    for evt in events:  # 按 seq 升序单遍扫描事件流（O(N) 线性聚合）
        etype = str(getattr(evt, "event_type", ""))  # 兼容 ORM 对象与轻量测试对象提取事件类型
        seq = int(getattr(evt, "seq", 0) or 0)  # 提取事件顺序号
        payload = getattr(evt, "payload", None) or {}  # 提取业务载荷字典
        created_at = getattr(evt, "created_at", None)  # 提取事件创建时间（用于计算节点耗时 ms）

        if etype == "node.started":  # 节点开始：打开一个新的 Span 并记入 open_spans 等待闭合
            node = str(payload.get("node") or "unknown")
            span = {
                "node": node,  # 节点名称（如 plan_agent / coding_agent / test_agent）
                "agent": payload.get("agent"),  # 对应的 Agent Profile 名称
                "start_seq": seq,  # 起始事件序号
                "end_seq": None,  # 结束事件序号（尚未闭合时为 None）
                "status": "running",  # 当前状态
                "iterations": 0,  # Agent 内部 ReAct 迭代轮数
                "tokens_used": 0,  # 该节点消耗的 Token
                "duration_ms": None,  # 节点总耗时（毫秒）
                "_started_at": created_at,  # 内部临时时间戳，返回前会剥离
            }
            open_spans[node] = span
            node_spans.append(span)

        elif etype in ("node.completed", "node.failed"):  # 节点完成或失败：闭合对应的 Span 并回填耗时与用量
            node = str(payload.get("node") or "unknown")
            span = open_spans.pop(node, None)  # 弹出之前打开的 Span
            if span is None:  # 容错处理：若事件流丢失了 node.started，则补建一条自闭合 Span
                span = {
                    "node": node,
                    "agent": payload.get("agent"),
                    "start_seq": seq,
                    "end_seq": seq,
                    "status": "completed" if etype == "node.completed" else "failed",
                    "iterations": 0,
                    "tokens_used": 0,
                    "duration_ms": None,
                    "_started_at": None,
                }
                node_spans.append(span)
            else:  # 正常配对闭合：填充结束序号、终态与毫秒耗时
                span["end_seq"] = seq
                span["status"] = "completed" if etype == "node.completed" else "failed"
                if span["_started_at"] is not None and created_at is not None:
                    span["duration_ms"] = max(
                        0, int((created_at - span["_started_at"]).total_seconds() * 1000)
                    )
            if payload.get("iterations") is not None:  # 回填 ReAct 迭代轮数
                span["iterations"] = int(payload["iterations"])
            usage = payload.get("usage")
            if isinstance(usage, dict):  # 回填节点 Token 消耗并累加到全局总 Token
                tok = int(usage.get("tokens_used", 0) or 0)
                span["tokens_used"] = tok
                total_tokens += tok

        elif etype == "tool.completed":  # 工具执行完成：更新全局工具计数与按工具名的耗时/失败分布
            total_tool_calls += 1
            tname = str(payload.get("tool_name") or "unknown")
            ok = bool(payload.get("ok", True))
            if not ok:
                failed_tool_calls += 1
            dur = int(payload.get("duration_ms", 0) or 0)
            entry = tools_by_name.setdefault(
                tname, {"calls": 0, "failures": 0, "total_duration_ms": 0}
            )
            entry["calls"] += 1
            if not ok:
                entry["failures"] += 1
            entry["total_duration_ms"] += dur

        elif etype == "approval.requested":  # 统计人工审批请求次数
            governance["approvals_requested"] += 1
        elif etype == "agent.context_compacted":  # 统计上下文压缩触发次数及节省 Token 总量
            governance["context_compactions"] += 1
            governance["compacted_tokens_saved"] += int(payload.get("saved_tokens", 0) or 0)
        elif etype == "tool.idempotent_skip":  # 统计写操作幂等跳过次数
            governance["idempotent_skips"] += 1
        elif etype == "agent.loop_detected":  # 统计死循环熔断次数
            governance["loop_detections"] += 1

    # 剥离仅用于计算耗时的内部临时字段 `_started_at`，保持 API 响应 Schema 干净
    for span in node_spans:
        span.pop("_started_at", None)

    return {  # 返回与 RunTraceResponse 严格对应的结构化 Trace 字典
        "run_id": run_id,
        "status": status,
        "total_events": len(events),
        "total_tokens": total_tokens,
        "node_spans": node_spans,
        "tool_summary": {
            "total_calls": total_tool_calls,
            "failed_calls": failed_tool_calls,
            "by_tool": tools_by_name,
        },
        "governance": governance,
    }

# ═════════════════════════════════════════════════════════════════
# 辅助
# ═════════════════════════════════════════════════════════════════


# 定义函数：接收事件递增序号 seq、事件类型字符串 event_type、事件数据字典 payload，返回符合 SSE 规范的字符串
def format_sse(seq: int, event_type: str, payload: dict) -> str:
    # 构造统一的外层“信封（envelope）”字典，将序号、事件类型和实际业务数据打包在一起
    # 这样前端只需解析 e.data 就能同时拿到事件类型和内容，无需依赖 SSE 原生的 event: 字段
    envelope = {"seq": seq, "type": event_type, "payload": payload}

    # 将字典序列化为单行 JSON 字符串：
    # 1. 未传 indent 参数，确保生成的 JSON 是一整行（字符串内部的换行符会被转义为 \\n），避免破坏 SSE 帧结构
    # 2. ensure_ascii=False：直接输出中文等非 ASCII 字符，不转义成 \uXXXX，减小体积并方便调试抓包
    # 3. default=str：兜底序列化器，遇到 UUID、datetime、Decimal 等 json 模块默认不支持的对象时，自动调用 str() 转换，防止抛 TypeError
    data = json.dumps(envelope, ensure_ascii=False, default=str)

    # 按照 W3C SSE (text/event-stream) 协议拼接帧：
    # - "id: {seq}\n"：告知浏览器当前事件 ID（填充前端 MessageEvent.lastEventId）
    # - "data: {data}\n"：携带序列化后的 JSON 载荷
    # - 末尾必须有连续两个换行符 "\n\n"，代表当前这一条 SSE 消息帧结束，触发浏览器立刻派发 onmessage 事件
    return f"id: {seq}\ndata: {data}\n\n"

# 定义内部辅助函数：接收任意类型的 status 对象，统一提取并返回其底层字符串表示
def _status_value(status: object) -> str:
    """取枚举的字符串值（兼容 StrEnum / 普通 Enum / str）。"""
    # 使用鸭子类型检查：如果对象拥有 .value 属性（如 Enum 或 StrEnum 实例），则取 status.value；
    # 否则（例如本身已经是 str 或其他基础类型），直接调用 str(status) 转为字符串
    #hasattr(status, "value") 是在判断 status 这个对象上有没有一个叫 value 的属性。
#     判断是不是枚举成员
# 在 Python 的 enum.Enum 里，每个枚举成员都有 .name 和 .value。
    return status.value if hasattr(status, "value") else str(status)

# 定义内部辅助函数：判断给定的状态是否属于运行终态（如已完成、已失败、已取消）
def _is_terminal(status: object) -> bool:
    try:
        # 1. 先用 _status_value(status) 拿到纯字符串
        # 2. 用 RunStatus(...) 将字符串构造成标准枚举实例（若字符串不在枚举定义内会抛出 ValueError）
        # 3. 交给状态机类 RunStateMachine.is_terminal() 判断该枚举是否属于终态集合
        return RunStateMachine.is_terminal(RunStatus(_status_value(status)))
    except ValueError:
        # 容错兜底：如果数据库里因为历史迁移或脏数据出现了未知状态值，捕获 ValueError 并安全返回 False（视为非终态），
        # 防止 SSE 轮询协程因单次枚举转换异常而直接崩溃中断连接
        return False
