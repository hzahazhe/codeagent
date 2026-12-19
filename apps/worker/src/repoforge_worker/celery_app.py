"""
Celery Worker 应用配置模块（celery_app.py）─────────────────────

本模块负责实例化全局唯一的 Celery 应用对象，并集中配置序列化格式、
任务超时、并发预取策略、多队列隔离路由以及 Outbox 定时中继任务（Beat）。

校招面试常考设计点：
1. `worker_prefetch_multiplier=1`：防止长耗时 Agent 任务被单个 Worker 过度预取，导致队列饥饿；
2. `task_soft_time_limit` + `task_time_limit`：软超时给代码优雅收尾的机会，硬超时强杀防僵尸进程；
3. `visibility_timeout=7200`：Redis Broker 下必须大于最长任务耗时，否则消息会被误判丢失并重复投递；
4. 多队列路由隔离：把重 IO/重 LLM 配额任务与高频轻量 Outbox 维护任务隔离，避免互相阻塞。
"""

# 启用延迟求值类型注解（PEP 563），允许在类型标注中使用尚未定义的前向引用且降低运行时开销
from __future__ import annotations

# 导入 Celery 核心应用类与 Worker 生命周期信号，用于为每个 Worker 进程配置独立 NullPool 数据库引擎
from celery import Celery
from celery.signals import worker_init, worker_process_init
# 导入项目全局配置单例（基于 pydantic-settings 从环境变量/.env 加载）
from repoforge_core.shared.infrastructure.settings import settings

# 实例化全局 Celery 应用对象，作为任务注册（@celery_app.task）与命令行启动（celery -A ...）的入口
celery_app = Celery(
    # 应用名称，通常与当前包名保持一致，用于自动推导默认任务命名前缀与日志标识
    "repoforge_worker",
    # 消息中间件（Broker）连接地址（如 Redis），用于接收生产者投递的任务消息
    broker=settings.celery_broker_url,
    # 结果存储后端（Result Backend）地址，用于保存任务状态（STARTED/SUCCESS/FAILURE）与返回值
    backend=settings.celery_result_backend,
)

# 批量更新 Celery 运行时配置项
celery_app.conf.update(
    # 指定任务参数序列化协议为 JSON：跨语言友好，且规避 pickle 反序列化带来的远程代码执行（RCE）风险
    task_serializer="json",
    # 限制 Worker 仅接受 JSON 格式消息，拒绝不安全的 pickle 载荷
    accept_content=["json"],
    # 指定任务执行结果写入 Backend 时同样采用 JSON 序列化
    result_serializer="json",
    # 统一使用 UTC 时区，确保跨地域部署与 Beat 定时调度时间一致，避免夏令时与本地时区歧义
    timezone="UTC",
    # 开启任务 STARTED 状态上报：默认 Celery 只上报 PENDING/SUCCESS/FAILURE，开启后前端能区分“排队中”与“执行中”
    task_track_started=True,
    # 每个 Worker 进程每次仅向 Broker 预取 1 个任务：
    # Agent 运行动辄数分钟，若使用默认值 4，会导致空闲 Worker 拿不到任务而某个 Worker 队列积压（队头阻塞）
    worker_prefetch_multiplier=1,
    # 软超时 1800 秒（30 分钟）：超时时抛出 SoftTimeLimitExceeded 异常，允许任务捕获后落库失败状态并清理资源
    task_soft_time_limit=1800,
    # 硬超时 1860 秒（31 分钟）：给软超时留出 60 秒收尾缓冲期，若仍未退出则直接 SIGKILL 强杀进程，防止死锁占满槽位
    task_time_limit=1860,
    # Redis 作为 Broker 时的不可见超时设为 7200 秒（2 小时）：
    # Redis 没有原生 AMQP ACK 通道，若任务耗时超过 visibility_timeout，Redis 会误以为 Worker 宕机而把消息重发给其他 Worker，
    # 导致同一 Run 被并发执行两次！因此该值必须显著大于 task_time_limit（1860s）
    broker_transport_options={"visibility_timeout": 7200},
    # 未命中显式路由规则时的兜底默认队列名称
    task_default_queue="agent_runs",
    # 显式声明 4 个业务隔离队列（交换机与路由键同名，对应直连交换模型）：
    # 生产环境可按队列分别扩缩容 Worker（例如 agent_runs 低并发高内存，maintenance 高频低资源）
    task_queues={
        # 核心 Agent 图执行与审批恢复队列：长耗时、消耗 LLM Token 配额
        "agent_runs": {"exchange": "agent_runs", "routing_key": "agent_runs"},
        # 仓库代码解析、切分与向量化索引队列：CPU/磁盘/网络重 IO 任务
        "indexing": {"exchange": "indexing", "routing_key": "indexing"},
        # 离线 Benchmark 评测套件队列：避免批量评测抢占线上用户 Run 的资源
        "evaluations": {"exchange": "evaluations", "routing_key": "evaluations"},
        # 系统维护类队列（如 Outbox Relay）：必须轻快且不被重任务阻塞，否则新任务发不出去
        "maintenance": {"exchange": "maintenance", "routing_key": "maintenance"},
    },
    # 任务名到目标队列的静态路由表（按顺序精确匹配，末项支持通配符兜底）
    task_routes={
        # 启动一次新的 Agent 工作流执行 -> 路由到 agent_runs 队列
        "repoforge.run_graph": {"queue": "agent_runs"},
        # 人工审批后恢复中断的 LangGraph 执行 -> 路由到 agent_runs 队列
        "repoforge.resume_run": {"queue": "agent_runs"},
        # 仓库全量/增量索引构建 -> 路由到 indexing 队列
        "repoforge.index_repository": {"queue": "indexing"},
        # 运行评测套件 -> 路由到 evaluations 队列
        "repoforge.run_evaluation": {"queue": "evaluations"},
        # 发件箱事件中继补偿任务 -> 路由到 maintenance 队列
        "repoforge.relay_outbox": {"queue": "maintenance"},
        # 僵死 Run 租约超时自动回收任务 -> 路由到 maintenance 队列
        "repoforge.recover_stale_runs": {"queue": "maintenance"},
        # 其余所有 repoforge.* 前缀的杂项/维护任务统一归口到 maintenance 队列
        "repoforge.*": {"queue": "maintenance"},
    },
    # ── 定时任务 ─────────────────────────────────────────
    # Outbox Relay 必须高频运行（1~3 秒），否则用户点"开始"后要等很久。
    # 生产环境建议同时部署 relay 的独立进程（celery beat 或独立 cron）。
    beat_schedule={
        # 定时任务注册名：每 2.0 秒触发一次 repoforge.relay_outbox，扫描 DB 中未投递的 Outbox 记录
        "relay-outbox": {
            "task": "repoforge.relay_outbox",
            "schedule": 2.0,
        },
        # 定时任务注册名：每 60.0 秒巡检一次租约过期的僵死 RUNNING 任务并安全回收
        "recover-stale-runs": {
            "task": "repoforge.recover_stale_runs",
            "schedule": 60.0,
        },
    },
    # Worker 启动时主动导入的任务模块列表：
    # 确保 @celery_app.task 装饰器在 Worker 进程初始化阶段就被执行，避免收到任务时报 NotRegistered 错误
    imports=[
        "repoforge_worker.tasks",
    ],
)


# ── Worker 进程数据库引擎隔离钩子 ──────────────────────────────────
# 为什么同时监听 worker_init（适配 Windows solo/threads 池）与 worker_process_init（适配 Linux prefork 子进程）？
# 1. Celery 同步任务通过 asyncio.run() 执行异步 DB 代码，每次会创建并关闭独立 Event Loop；
#    切换为 NullPool 后，每次会话退出立即释放连接，彻底消除 "Event loop is closed" / 跨 Loop 复用崩溃；
# 2. Linux prefork 模式下子进程绝不能复用父进程 fork 前遗留的 TCP socket，必须重建干净的引擎实例。
@worker_init.connect
@worker_process_init.connect
def _configure_worker_db_pool(**_kwargs: object) -> None:
    """在 Celery Worker 启动及子进程 fork 后，将全局数据库引擎切换为 NullPool。"""
    from repoforge_core.shared.infrastructure.database import use_null_pool

    use_null_pool()
