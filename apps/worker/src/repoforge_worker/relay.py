"""
Outbox Relay（事务发件箱中继）─────────────────────────────────

**要解决的问题**

创建一次 Run 需要做两件事：
1. 往数据库写 runs / run_events
2. 通知 Celery "去执行这个 Run"

这两步跨了两个系统，没有分布式事务。典型故障：
写库成功、发消息失败 → 用户看到"运行中"，但永远没人执行。

**解决方案**

把"要发消息"这件事也写进数据库（同一事务里写 outbox_messages），
再由本模块的定时任务扫描未发布的消息，补投给 Celery：

    写库+写outbox（原子） → relay 扫表 → 投递 Celery → 标记 published_at

结果是"至少一次投递"：
- 消息不会丢（只要 DB 在）；
- 极端情况下可能重复投递，所以消费者必须幂等
  （run_graph 靠 Run 状态判断，已终态/已领跑的直接跳过）。

投递失败不要紧：published_at 仍为 NULL，下一轮会再试。
"""

from __future__ import annotations  # 启用延迟求值类型注解

from datetime import UTC, datetime  # UTC 时间戳，用于标记 outbox 消息的发布完成时间
from typing import Any  # 通用类型注解

from sqlalchemy import select  # SQLAlchemy 异步查询构造器

from repoforge_worker.celery_app import celery_app  # Celery 应用实例（负责向 Redis Broker 投递异步任务）

# 静态路由表：topic（数据库发件箱主题名）→ (Celery 任务名, 目标队列名, 从 payload 抽取位置参数的 lambda)
# 通过集中式路由表把“业务事件”与“后台队列解耦”，新增异步任务只需注册一条映射
TOPIC_ROUTES: dict[str, tuple[str, str, Any]] = {
    "agent.run.requested": (  # 新建 Run 请求
        "repoforge.run_graph",  # 对应 Worker 任务名
        "agent_runs",  # 投递到 agent_runs 队列
        lambda payload: [payload.get("run_id")],  # 抽取位置参数 [run_id]
    ),
    "agent.run.resume": (  # 人工审批通过/拒绝或手动恢复 Run 请求
        "repoforge.resume_run",  # 对应恢复执行任务名
        "agent_runs",  # 投递到 agent_runs 队列
        lambda payload: [payload.get("run_id"), payload.get("decision")],  # 抽取 [run_id, 审批决定字典]
    ),
    "repository.index.requested": (  # 仓库代码索引构建请求
        "repoforge.index_repository",
        "indexing",  # 独立队列，避免慢索引任务阻塞实时 Agent Run
        lambda payload: [payload.get("repository_id")],
    ),
    "evaluation.run.requested": (  # 离线评测套件执行请求
        "repoforge.run_evaluation",
        "evaluations",  # 独立队列，隔离大批量评测流量
        lambda payload: [payload.get("suite_id")],
    ),
}


async def relay_once(limit: int = 50) -> dict[str, Any]:
    """
    扫描并投递一轮未发送的 outbox 消息（每次最多处理 limit 条，防止长事务锁表）。

    返回 {"scanned": n, "published": m, "failed": k}，便于在 Flower/日志里观察吞吐与积压。
    """
    # 延迟导入 ORM 与数据库会话工厂，避免模块导入期即触发数据库引擎初始化
    from repoforge_core.runs.orm_models import OutboxMessage
    from repoforge_core.shared.infrastructure.database import AsyncSessionLocal

    published = 0  # 本轮成功投递到 Celery Broker 的消息计数
    failed = 0  # 本轮投递失败或无法识别的消息计数

    async with AsyncSessionLocal() as session:  # 在单个数据库事务内完成“锁定 -> 投递 -> 标记已发布”
        # 生产级高并发关键设计：PostgreSQL 行级悲观锁 `FOR UPDATE SKIP LOCKED`
        # 当多个 Celery Beat / Worker 并发扫描 outbox_messages 时：
        # - 已锁定行会被其他并发实例自动跳过（不阻塞、不死锁）；
        # - 确保同一批未发布消息在事务提交前不会被重复投递到 Celery。
        rows = list(
            (
                await session.execute(
                    select(OutboxMessage)
                    .where(OutboxMessage.published_at.is_(None))  # 只扫描尚未发布的消息
                    .order_by(OutboxMessage.created_at)  # 按创建先后顺序 FIFO 投递
                    .limit(limit)  # 单批上限，控制事务耗时与内存峰值
                    .with_for_update(skip_locked=True)  # 跳过其他并发 Relay 正在处理的行
                )
            )
            .scalars()
            .all()
        )

        for message in rows:  # 逐条将发件箱记录投递到对应的 Celery 队列
            route = TOPIC_ROUTES.get(message.topic)  # 查找该 topic 对应的投递路由
            if route is None:
                # 未知 topic（例如旧版本遗留或脏数据）：直接标记已处理并计入 failed，避免“毒丸消息”永远堵在队头
                message.published_at = datetime.now(UTC)
                failed += 1
                continue

            task_name, queue, extract = route  # 解包目标 Celery 任务名、队列与参数提取器
            try:
                args = extract(message.payload or {})  # 从 JSON payload 提取任务位置参数
                if not args or args[0] is None:  # 防御性校验：缺失主键参数视为非法载荷
                    raise ValueError("payload 缺少必要字段")
                celery_app.send_task(task_name, args=args, queue=queue)  # 向 Redis Broker 投递异步任务
                message.published_at = datetime.now(UTC)  # 投递成功后立即记录发布时间（下轮不再扫描）
                published += 1
            except Exception:  # noqa: BLE001 - Broker 抖动或参数异常时保留 published_at=NULL，留待下一轮自动重试
                failed += 1

        await session.commit()  # 统一提交本批消息的 published_at 更新，并释放 FOR UPDATE 行锁

    return {"scanned": len(rows), "published": published, "failed": failed}  # 返回本轮中继监控指标


async def recover_expired_leases(limit: int = 20) -> dict[str, Any]:
    """
    僵死 Run 自动回收器（接入 `repoforge_core.runs.lease.Lease` 领域判定）。

    扫描处于 `RUNNING` 态且 `lease_expires_at <= now` 的孤儿 Run（通常由 Worker OOM / SIGKILL 导致）：
    - 使用 `FOR UPDATE SKIP LOCKED` 避免多实例重复回收；
    - 通过 `Lease.is_expired()` 复核租约确已过期；
    - 将其标记为 `FAILED`、清空租约并递增 `version`，同时写入 `run.lease_expired` 审计事件，
      让前端明确看到“Worker 心跳超时已回收”，绝不永久卡死在 RUNNING。
    """
    from repoforge_core.runs.lease import Lease
    from repoforge_core.runs.orm_models import Run, RunStatus
    from repoforge_core.shared.infrastructure.database import AsyncSessionLocal
    from repoforge_worker.events import RunEventPublisher

    now = datetime.now(UTC)
    now_ts = now.timestamp()
    recovered_ids: list[str] = []

    async with AsyncSessionLocal() as session:
        stale_runs = list(
            (
                await session.execute(
                    select(Run)
                    .where(
                        Run.status == RunStatus.RUNNING,
                        Run.lease_expires_at.is_not(None),
                        Run.lease_expires_at <= now,
                    )
                    .order_by(Run.lease_expires_at.asc())
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        for run in stale_runs:
            lease = Lease(
                owner=str(run.lease_owner or ""),
                expires_at=run.lease_expires_at.timestamp() if run.lease_expires_at else 0.0,
                version=int(run.version or 1),
            )
            if not lease.is_expired(now_ts):
                continue
            expired_owner = run.lease_owner or "unknown"
            run.status = RunStatus.FAILED
            run.error_message = f"Worker 租约已过期（原持有者={expired_owner}），任务已自动回收"
            run.lease_owner = None
            run.lease_expires_at = None
            run.version = int(run.version or 1) + 1
            recovered_ids.append(str(run.id))
        await session.commit()

    # 提交状态后再追加审计事件，避免事件发射器持有外层行锁
    for rid in recovered_ids:
        from uuid import UUID

        pub = RunEventPublisher(AsyncSessionLocal, UUID(rid))
        try:
            await pub.emit_raw("run.lease_expired", {"reason": "worker_lease_timeout"})
        finally:
            await pub.close()

    return {"scanned": len(stale_runs), "recovered": len(recovered_ids), "run_ids": recovered_ids}
