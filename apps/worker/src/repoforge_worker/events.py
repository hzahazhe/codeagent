"""
运行事件发布器 ────────────────────────────────────────────────

Agent 每走一步，都要产生"可审计、可实时看到"的事件。

一次事件要同时做三件事：

    1. 写入 run_events 表（持久化、可补读、append-only）
    2. 通过 Redis Pub/Sub 推送（让 SSE 立即收到，不用等轮询）
    3. 更新 Run 的 usage（Token、工具调用次数）

关键设计：

**① seq 连续递增**
同一 Run 内 seq 必须严格连续（1,2,3...），
SSE 客户端断线重连时用 `last-event-id=seq` 补读，靠它定位。
这里用 "当前最大 seq + 1" 计算，并在唯一约束 (run_id, seq) 上兜底。

**② 每个事件独立提交**
不要攒批。因为前端在等实时反馈，
攒 10 个事件再提交会让界面"卡 10 秒才动一下"。

**③ 发射器绝不影响主流程**
写库失败、Redis 挂了，都不能让 Agent 停下来——
观测是"尽力而为"，业务是"必须完成"。
"""

# 启用延迟求值类型注解（PEP 563），提升导入速度并支持前向类型引用
from __future__ import annotations

# 标准库 asyncio：提供进程内异步互斥锁，防止并行多智能体同时写事件引发 (run_id, seq) 竞态冲突
import asyncio
# 标准库 contextlib：提供 suppress() 用于优雅忽略清理阶段的异常
import contextlib
# 标准库 json：用于将事件字典序列化为 JSON 字符串推送到 Redis Pub/Sub
import json
# 标准库 dataclass/field：自动生成 __init__ 等样板方法，并用 default_factory 为每个实例创建独立锁
from dataclasses import dataclass, field
# 标准库 UTC/datetime：生成带 UTC 时区的 ISO-8601 时间戳
from datetime import UTC, datetime
# 类型标注工具：Any 表示动态类型
from typing import Any
# 标准库 UUID：强类型标识运行实例 run_id
from uuid import UUID

# 导入全局配置单例（用于读取 settings.redis_url）
from repoforge_core.shared.infrastructure.settings import settings
# 导入 SQLAlchemy 聚合函数（func.max / func.coalesce）、查询构造器（select）与唯一键冲突异常（IntegrityError）
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
# 导入 SQLAlchemy 异步会话及会话工厂类型，用于类型标注
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


# 使用 dataclass 声明事件发布器，每个正在执行的 Run 持有一个独立实例
@dataclass
class RunEventPublisher:
    """
    把 Agent 事件落库 + 推送到 Redis。

    用法:
        publisher = RunEventPublisher(session_factory, run_id)
        await publisher.emit(HarnessEvent("node.started", {...}))
    """

    # 异步数据库会话工厂：每次发事件开启独立短事务提交，避免长事务锁表或事件延迟可见
    session_factory: async_sessionmaker[AsyncSession]
    # 当前绑定的 Run 唯一标识，决定写入哪条 Run 的事件流及推送到哪个 Redis 频道
    run_id: UUID
    # 进程内缓存的当前最大事件序号（0 表示尚未初始化，首次发送时需查库对齐）
    _seq: int = 0
    # 懒加载的异步 Redis 客户端实例（避免在构造阶段就建立网络 IO 连接）
    _redis: Any = None
    # 进程内异步互斥锁：多智能体 ParallelDAGExecutor 同波次并发 emit 时，强制串行化 seq 分配与写库，杜绝撞键丢事件
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    # ── 主入口 ────────────────────────────────────────────────

    # 面向 AgentHarness 和 LangGraph 节点的统一异步回调入口（满足 Emitter 协议）
    async def emit(self, event: Any) -> None:
        """
        发布一个事件。

        参数 event 兼容两种形态：
        - HarnessEvent(event_type=..., payload=...)
        - dict {"event_type": ..., "payload": ...}
        这样 Harness 和 Graph 都能直接用它，不需要包一层。
        """
        # 将不同形态的事件对象规范化为 (事件类型字符串, 载荷字典) 二元组
        event_type, payload = _normalize(event)
        # 防御性检查：事件类型为空时直接忽略，不写入脏数据
        if not event_type:
            return
        try:
            # 执行真正的落库 + Redis 实时广播
            await self.emit_raw(event_type, payload)
        # 宽泛异常捕获：可观测性遵循“尽力而为（Best-Effort）”原则，绝不能因写日志/推消息失败而中断 Agent 主流程
        except Exception:  # noqa: BLE001 - 观测失败不阻塞业务
            return

    # 底层发布接口：加锁串行化序号分配 + 撞键重查重试 + 落库后再推 Redis，确保并发不丢不乱序
    async def emit_raw(
        self, event_type: str, payload: dict[str, Any], visibility: str = "user"
    ) -> int:
        """写入一条事件并推送，返回分配到的 seq。"""
        # 延迟导入 ORM 模型：避免模块顶层循环导入并缩短 Worker 冷启动时间
        from repoforge_core.runs.orm_models import RunEvent

        # 关键并发保护：多智能体同波次并发调用 emit() 时必须串行分配 seq 并提交，
        # 否则多个协程会同时查到同一个 MAX(seq) 再各自 +1 撞上 uq_run_event_seq 唯一约束。
        async with self._lock:
            seq = 0
            # 最多重试 3 次：若其他进程（如审批接口/恢复任务）恰好插入了同序号事件，自动重查 MAX(seq) 对齐
            for attempt in range(3):
                seq = await self._next_seq()
                async with self.session_factory() as session:
                    session.add(
                        RunEvent(
                            run_id=self.run_id,
                            seq=seq,
                            event_type=event_type,
                            payload=payload,
                            # visibility 控制前端可见性（例如 "user" 对用户展示，"internal" 仅内部调试）
                            visibility=visibility,
                        )
                    )
                    try:
                        # 先落库成功再推 Redis，防止前端收到推送后查库却查不到（读写一致性）
                        await session.commit()
                        break
                    except IntegrityError:
                        # 唯一约束 (run_id, seq) 冲突：回滚事务并清空本地 seq 缓存，下一轮重查数据库最新 MAX(seq)
                        await session.rollback()
                        self._seq = 0
                        if attempt == 2:
                            raise

            # 仍在锁内按 seq 顺序推送 Redis，保证订阅者收到的实时推送序号严格递增
            await self._publish(seq, event_type, payload)
            return seq

    # ── 内部 ──────────────────────────────────────────────────

    # 分配下一个单调递增的事件序号（兼容重试/审批恢复后接着已有 seq 继续递增的场景）
    async def _next_seq(self) -> int:
        """
        分配下一个事件序号。

        进程内缓存 + 数据库探测：
        - 首次调用时查一次 max(seq)，之后 +1 递增；
        - 单 Run 单 Worker 执行，所以不需要分布式锁。
        """
        # 延迟导入 RunEvent ORM 模型
        from repoforge_core.runs.orm_models import RunEvent

        # 首次调用（或进程重启/审批恢复新建 Publisher 后），从数据库探测当前已有最大 seq
        if self._seq == 0:
            async with self.session_factory() as session:
                # 执行 SELECT COALESCE(MAX(seq), 0) FROM run_events WHERE run_id = :run_id
                # 使用 coalesce 确保空表时返回 0 而不是 NULL
                result = await session.execute(
                    select(func.coalesce(func.max(RunEvent.seq), 0)).where(
                        RunEvent.run_id == self.run_id
                    )
                )
                # 提取标量结果并转为整型缓存到实例属性，后续事件无需每次都查一次 MAX(seq)
                self._seq = int(result.scalar() or 0)
        # 内存序号加 1，保证同一 Run 进程生命周期内严格递增
        self._seq += 1
        return self._seq

    # 将事件打包为 JSON 并发布到 Redis Pub/Sub 频道（实现毫秒级前端实时推送）
    async def _publish(self, seq: int, event_type: str, payload: dict[str, Any]) -> None:
        """推送到 Redis 频道（失败静默，SSE 还有轮询兜底）。"""
        try:
            # 懒获取异步 Redis 客户端连接
            redis = await self._client()
            # 序列化推送消息体，带上 seq（供前端去重和更新 last-event-id）与 UTC 时间戳
            message = json.dumps(
                {
                    "seq": seq,
                    "type": event_type,
                    "payload": payload,
                    "ts": datetime.now(UTC).isoformat(),
                },
                # 保留中文字符不转义为 \uXXXX，便于调试阅读且减小传输体积
                ensure_ascii=False,
                # 兜底序列化函数：遇到 UUID、datetime、Path 等非标准 JSON 类型自动转字符串，防止抛 TypeError
                default=str,
            )
            # 推送到按 run_id 隔离的专属频道，API 层 SSE 接口会 SUBSCRIBE 同名频道
            await redis.publish(f"run:{self.run_id}:events", message)
        # Redis 不可用时静默失败：因为事件已落库，SSE 端会通过定时轮询 DB 兜底补发，保证最终可见
        except Exception:  # noqa: BLE001
            return

    # 懒初始化异步 Redis 客户端（单例复用于当前 Run 的全部事件，避免频繁建连断连）
    async def _client(self) -> Any:
        if self._redis is None:
            # 延迟导入 redis.asyncio，减少未使用 Redis 的单元测试依赖开销
            import redis.asyncio as aioredis

            # 根据配置 URL 创建异步客户端，decode_responses=True 表示响应自动解码为 str 而非 bytes
            self._redis = aioredis.from_url(settings.redis_url, decode_responses=True)
        return self._redis

    # 释放持有的 Redis 连接池资源，应在 Run 执行结束的 finally 块中调用防止连接泄漏
    async def close(self) -> None:
        if self._redis is not None:
            # 关闭连接时抑制任何网络/事件循环已关闭异常，确保清理流程本身不抛错
            with contextlib.suppress(Exception):
                await self._redis.aclose()
            # 重置引用，避免悬空句柄被二次关闭
            self._redis = None


# 内部辅助函数：适配器模式，将不同来源的事件对象统一提取为 (event_type, payload) 二元组
def _normalize(event: Any) -> tuple[str, dict[str, Any]]:
    """把 HarnessEvent / dict 统一成 (event_type, payload)。"""
    # 分支 1：如果传入的是普通字典，通过 .get() 安全取值，并将 None 载荷兜底为空字典
    if isinstance(event, dict):
        return str(event.get("event_type", "")), dict(event.get("payload") or {})
    # 分支 2：如果传入的是 dataclass / 对象（如 HarnessEvent），通过 getattr() 提取属性并浅拷贝载荷
    return (
        str(getattr(event, "event_type", "")),
        dict(getattr(event, "payload", {}) or {}),
    )
