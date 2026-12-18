"""
任务 API 路由 ──────────────────────────────────────────────

处理软件工程任务（Task）的 CRUD 以及为其触发执行实例（Run）:
- POST /api/v1/tasks             创建任务
- GET  /api/v1/tasks             任务列表（支持按仓库过滤）
- GET  /api/v1/tasks/{id}        任务详情
- POST /api/v1/tasks/{id}/runs   为任务创建一次新的 Agent 运行（核心入口）

校招面试核心亮点（为什么 Task 和 Run 要拆成两张表？）：
- **Task** 代表用户提的一个需求/问题（"修一下登录超时 Bug"），是业务语义层；
- **Run** 代表对该 Task 的一次具体 Agent 执行尝试（第 1 次可能失败或被拒，可以换参数再起第 2 次 Run）。
- **单事务四合一原子写入（Transactional Outbox）**：
  在 `POST /tasks/{id}/runs` 中，创建 Run + 写入首个 RunEvent + 推进 Task 状态 + 写入 OutboxMessage
  全部落在同一个数据库事务中：要么一起成功，要么一起回滚。彻底避免 API 崩溃产生"孤儿 Run"或"事件丢失"。
"""

# 启用 PEP 563 延迟求值类型注解
from __future__ import annotations

# datetime 用于任务与运行的创建时间字段
from datetime import datetime
# Annotated 配合 FastAPI Depends 声明依赖注入
from typing import Annotated
# UUID 用于任务、仓库与运行主键强类型校验
from uuid import UUID

# APIRouter 组织路由；Depends 依赖注入；HTTPException 返回错误；Query 声明查询参数约束
from fastapi import APIRouter, Depends, HTTPException, Query
# BaseModel 定义 DTO；Field 声明字段校验边界与默认值工厂
from pydantic import BaseModel, Field
# 导入核心运行域 ORM 模型与状态枚举
from repoforge_core.runs.orm_models import OutboxMessage, Run, RunStatus, Task, TaskStatus, TaskType
# get_session 注入每个请求独立的异步数据库会话
from repoforge_core.shared.infrastructure.database import get_session
# AsyncSession 异步会话类型
from sqlalchemy.ext.asyncio import AsyncSession

# 创建任务子路由器，统一前缀 /api/v1/tasks
router = APIRouter(prefix="/api/v1/tasks", tags=["tasks"])


# ═════════════════════════════════════════════════════════════════
# DTO（请求与响应数据契约）
# ═════════════════════════════════════════════════════════════════


class TaskCreateRequest(BaseModel):
    """创建任务请求 DTO。"""

    repository_id: UUID = Field(..., description="仓库 ID")  # 任务所属的目标代码仓库 UUID
    task_type: str = Field(..., description="任务类型: code_question | bug_fix | small_feature")  # 任务分类，决定是否涉及写操作审批
    title: str = Field(..., min_length=1, max_length=500)  # 任务简短标题，非空且限制 500 字符内
    request: str = Field(..., min_length=1, description="任务详细描述")  # 用户的完整需求或问题描述
    base_revision: str | None = Field(None, description="基准 commit SHA")  # 可选：指定从哪个 Git commit 开展工作
    constraints: dict = Field(default_factory=dict, description="约束条件")  # 可选：额外约束（如禁止修改的目录、测试要求）


class TaskResponse(BaseModel):
    """任务响应 DTO。"""

    id: UUID                           # 任务唯一 ID
    repository_id: UUID                # 关联仓库 ID
    task_type: str                     # 任务类型
    title: str                         # 任务标题
    request: str                       # 需求正文
    status: str                        # 任务当前状态（如 open / in_progress / completed）
    constraints: dict = {}             # 约束配置字典
    created_at: datetime | None = None  # 创建时间

    # 开启 Pydantic v2 ORM 模式，支持 TaskResponse.model_validate(task_orm)
    model_config = {"from_attributes": True}


class RunCreateRequest(BaseModel):
    """为任务创建一次新运行的请求 DTO。"""

    mode: str = Field(default="bug_fix", description="运行模式")  # 运行模式（影响 Agent 行为策略）
    graph_key: str = Field(default="software_change_v1", description="Graph 模板")  # 要执行的 LangGraph 编排图模板标识
    base_revision: str | None = Field(default=None, description="基准 commit SHA")  # 本次运行锁定的基准 Git commit
    budgets: dict = Field(default_factory=dict, description="预算配置")  # 资源预算（如 max_tokens / max_steps / 超时时间）


class RunResponse(BaseModel):
    """运行响应 DTO。"""

    id: UUID                           # Run 唯一 ID
    task_id: UUID                      # 所属 Task ID
    status: str                        # 当前运行状态（刚创建时为 queued）
    graph_key: str                     # 使用的 LangGraph 图模板键
    langgraph_thread_id: str = ""      # LangGraph Checkpoint 线程 ID（用于断点续跑与审批恢复）
    created_at: datetime | None = None  # 创建时间

    # 开启 ORM 属性自动映射
    model_config = {"from_attributes": True}


# ═════════════════════════════════════════════════════════════════
# 路由实现
# ═════════════════════════════════════════════════════════════════


# 注册 POST /api/v1/tasks；status_code=202 表示请求已受理
@router.post("", status_code=202, response_model=TaskResponse)
async def create_task(
    body: TaskCreateRequest,  # 创建任务请求体
    session: Annotated[AsyncSession, Depends(get_session)],  # 异步数据库会话
) -> TaskResponse:
    """
    创建新任务。

    任务类型说明:
    - code_question: 代码问答（只读检索与分析，不改代码，无需人工审批）
    - bug_fix: Bug 修复（涉及代码修改与补丁应用，需要人机审批门禁）
    - small_feature: 小功能开发（完整规划、编码、测试与审批流）
    """
    # 构造 Task ORM 实体；TaskType(body.task_type) 将字符串转换为强类型枚举，初始状态为 OPEN
    task = Task(
        repository_id=body.repository_id,
        task_type=TaskType(body.task_type),
        title=body.title,
        request=body.request,
        constraints=body.constraints,
        status=TaskStatus.OPEN,
    )

    # 添加到会话并提交事务落盘
    session.add(task)
    await session.commit()
    # 刷新实体以获取数据库生成的 id 和 created_at
    await session.refresh(task)

    # 转换为响应 DTO 返回
    return TaskResponse.model_validate(task)


class TaskListResponse(BaseModel):
    """任务列表响应 DTO（前端 tasks 页面统一使用 items + total 结构）。"""

    items: list[TaskResponse]  # 当前返回的任务列表
    total: int                 # 满足过滤条件的任务总数


# 注册 GET /api/v1/tasks
@router.get("", response_model=TaskListResponse)
async def list_tasks(
    session: Annotated[AsyncSession, Depends(get_session)],  # 异步数据库会话
    repository_id: UUID | None = Query(default=None, description="按仓库过滤"),  # 可选：只看某个仓库的任务
    limit: int = Query(default=50, ge=1, le=200),  # 返回条数限制（1~200）
) -> TaskListResponse:
    """获取任务列表（默认按创建时间倒序）。"""
    # 局部导入 SQLAlchemy 聚合函数 func 与查询构造器 select
    from sqlalchemy import func, select

    # 构造列表查询：按创建时间倒序并加 limit
    stmt = select(Task).order_by(Task.created_at.desc()).limit(limit)
    # 构造总数统计查询，保证与列表使用完全一致的过滤条件
    count_stmt = select(func.count()).select_from(Task)
    # 若指定了 repository_id，两条 SQL 同时叠加 WHERE 条件，避免 total 与过滤结果不匹配
    if repository_id is not None:
        stmt = stmt.where(Task.repository_id == repository_id)
        count_stmt = count_stmt.where(Task.repository_id == repository_id)

    # 执行列表查询
    result = await session.execute(stmt)
    # 执行总数查询，None 时兜底 0
    total = (await session.execute(count_stmt)).scalar() or 0
    # 组装分页结果返回
    return TaskListResponse(
        items=[TaskResponse.model_validate(task) for task in result.scalars().all()],
        total=int(total),
    )


# 注册 GET /api/v1/tasks/{task_id}
@router.get("/{task_id}", response_model=TaskResponse)
async def get_task(
    task_id: UUID,  # 路径参数：任务 UUID
    session: Annotated[AsyncSession, Depends(get_session)],  # 异步数据库会话
) -> TaskResponse:
    """获取单个任务详情。"""
    # 局部导入 select
    from sqlalchemy import select

    # 按主键查询任务
    stmt = select(Task).where(Task.id == task_id)
    result = await session.execute(stmt)
    task = result.scalar_one_or_none()

    # 任务不存在返回 404 Not Found
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")

    # 转换为响应 DTO 返回
    return TaskResponse.model_validate(task)


# 注册 POST /api/v1/tasks/{task_id}/runs；返回 202 Accepted（Agent 执行是长耗时异步任务）
@router.post("/{task_id}/runs", status_code=202, response_model=RunResponse)
async def create_run(
    task_id: UUID,  # 路径参数：所属任务 UUID
    body: RunCreateRequest,  # 本次运行的模式、图模板与预算配置
    session: Annotated[AsyncSession, Depends(get_session)],  # 异步数据库会话
) -> RunResponse:
    """
    为指定任务创建一次新的 Agent 运行。

    这是 RepoForge 最核心的写接口——创建 Run 会严格遵守以下可靠性链路:
    1. 在同一个数据库事务内原子完成：创建 Run + 写首个 RunEvent + 推进 Task 状态 + 写 OutboxMessage
    2. 事务提交后：独立的 Outbox Relay 轮询发件箱并安全投递到 Celery 队列
    3. Celery Worker 消费任务并驱动 LangGraph AgentGraph 执行

    面试考点：为什么不能先 commit 再直接 `celery_app.send_task()`？
    因为如果 commit 成功后、send_task 前进程崩溃或 Redis 抖动，就会留下一个状态永远停在 `QUEUED`
    却无人消费的"僵尸 Run"。Transactional Outbox 把跨系统双写转化为单库本地事务，彻底解决该问题。
    """
    # 局部导入 select 校验父任务存在性
    from sqlalchemy import select

    # 查询目标 Task，确保不能给不存在的任务创建 Run（应用层显式校验，给出友好 404 而不是外键 500 报错）
    stmt = select(Task).where(Task.id == task_id)
    result = await session.execute(stmt)
    task = result.scalar_one_or_none()

    # 父任务不存在，返回 404 Not Found
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")

    # 1. 创建 Run 实体，初始状态设为 QUEUED（已排队，待 Worker 领取）
    run = Run(
        task_id=task_id,
        graph_key=body.graph_key,
        mode=body.mode,
        base_revision=body.base_revision,
        budgets=body.budgets,
        status=RunStatus.QUEUED,
    )

    # 加入会话并执行 flush()：在不提交事务的前提下拿到数据库/ORM 生成的 run.id，供后续外键和 payload 引用
    session.add(run)
    await session.flush()  # 获取 run.id

    # LangGraph 的 Checkpoint（断点续跑/人机中断恢复）依赖唯一的 thread_id，
    # 直接复用 str(run.id) 最自然且幂等：同一个 Run 无论是重试还是审批后恢复，都能精准落回同一条 checkpoint 线程
    run.langgraph_thread_id = str(run.id)

    # 2. 在同一事务中写入首条事件日志（seq=1，Event Sourcing / 审计时间线起点）
    from repoforge_core.runs.orm_models import RunEvent

    evt = RunEvent(
        run_id=run.id,                                               # 关联刚创建的 Run
        seq=1,                                                       # 事件序号从 1 开始单调递增，便于前端 SSE 增量拉取与断线重连
        event_type="run.queued",                                     # 首个生命周期事件：已入队
        payload={"mode": body.mode, "graph_key": body.graph_key},    # 记录启动快照参数便于回放与排错
    )
    session.add(evt)

    # 3. 联动推进父任务状态：既然已经有新 Run 启动，Task 就从 OPEN 变为 IN_PROGRESS
    task.status = TaskStatus.IN_PROGRESS

    # 4. 同事务写入 OutboxMessage（保证向 Celery 发布的最终一致性与不丢失）
    outbox = OutboxMessage(
        topic="agent.run.requested",                                 # 通知 Relay 投递到 Agent 执行队列
        key=str(run.id),                                             # 消息键使用 run.id，便于追踪与幂等控制
        payload={"run_id": str(run.id), "graph_key": body.graph_key},  # 携带 Worker 拉取上下文所需的最小元数据
    )
    session.add(outbox)

    # 原子提交上述全部 4 项写操作（Run + RunEvent + Task 状态更新 + OutboxMessage）
    await session.commit()
    # 刷新 run 实体确保返回字段（如 created_at）完整最新
    await session.refresh(run)

    # 序列化为 RunResponse 返回（前端拿到 run.id 后即可建立 SSE 订阅实时查看执行过程）
    return RunResponse.model_validate(run)
