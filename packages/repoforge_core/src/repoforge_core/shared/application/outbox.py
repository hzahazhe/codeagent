"""
Transactional outbox pattern for reliable Celery task publishing.

事务性发件箱（Transactional Outbox Pattern）领域消息模型（校招后端架构高频考点！）：

解决的核心痛点——"双写一致性问题"：
如果 API 在写完 PostgreSQL 数据库（如创建 Run 记录）后直接调用 Celery/Redis 投递任务，会出现两种致命不一致：
1. 先写 DB、提交事务，再发消息 → 若发消息前进程崩溃或 Redis 抖动，DB 里有 Run 但永远没人执行（消息丢失）
2. 先写 DB，事务未提交就发消息 → Worker 速度太快立刻去查 DB，结果查不到尚未提交的 Run（脏读/找不到记录）

Transactional Outbox 解决方案：
1. 在**同一个数据库本地事务**里，同时写入业务数据（如 Run）和一条 `OutboxMessage` 记录；
2. 借助关系型数据库的 ACID 原子性，两者要么一起成功提交，要么一起回滚；
3. 事务提交后，由后台 Relay/Dispatcher 轮询（或借助事务后钩子）读取 `published_at IS NULL` 的 Outbox 记录，
   投递到 Celery/Redis，投递成功后再将 `published_at` 置为当前时间（配合下游幂等消费实现 At-Least-Once 可靠交付）。
"""

# 延迟求值类型注解：允许静态工厂方法直接以 OutboxMessage 作为返回类型标注
from __future__ import annotations

# dataclass 简洁定义消息结构体；field 用于提供可变对象和动态时间的默认工厂
from dataclasses import dataclass, field
# UTC 与 datetime 用于记录消息创建时间与投递完成时间
from datetime import UTC, datetime
# UUID 作为消息唯一主键（也可用于消费端幂等去重）；uuid4 生成默认随机标识
from uuid import UUID, uuid4


@dataclass
class OutboxMessage:
    """待在数据库事务提交后可靠发布到 Celery 队列的发件箱消息实体。"""

    # 发件箱消息唯一 ID（可透传给队列作为消息幂等 ID）
    id: UUID = field(default_factory=uuid4)
    # 消息主题/路由键（如 "agent.run.requested"），Dispatcher 据此决定投递到哪个 Celery 任务
    topic: str = ""
    # 分区键/业务聚合键（通常为 run_id 或 repository_id），便于按实体维度保序或日志追踪
    key: str = ""
    # JSON 可序列化的消息业务载荷字典；用 default_factory=dict 防止跨实例共享同一字典
    payload: dict = field(default_factory=dict)
    # 实际成功发布到消息队列的 UTC 时间；为 None 表示"尚未发布，等待 Dispatcher 扫描补发"
    published_at: datetime | None = None
    # 消息写入发件箱的 UTC 创建时间，用于监控投递延迟（published_at - created_at）与 FIFO 排序
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    # 静态工厂方法：封装"发起 Agent Run"的 topic 和 payload 契约，避免业务代码四处硬编码字符串
    @staticmethod
    def create_run_request(run_id: UUID) -> OutboxMessage:
        """Create an outbox message for a new agent run.（创建触发新 Agent Run 执行的发件箱消息）"""
        return OutboxMessage(
            topic="agent.run.requested",  # 约定主题名：请求执行一个 Agent Run
            key=str(run_id),  # 以 run_id 字符串作为聚合路由键
            payload={"run_id": str(run_id)},  # UUID 转为字符串确保 JSON 序列化兼容
        )

    # 静态工厂方法：封装"触发仓库代码索引"的 topic 和 payload 契约
    @staticmethod
    def create_index_request(repository_id: UUID) -> OutboxMessage:
        """Create an outbox message for repository indexing.（创建触发仓库后台索引的发件箱消息）"""
        return OutboxMessage(
            topic="repository.index.requested",  # 约定主题名：请求对指定仓库执行代码索引
            key=str(repository_id),  # 以 repository_id 字符串作为聚合路由键
            payload={"repository_id": str(repository_id)},  # 传递待索引的仓库 ID
        )
