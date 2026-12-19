"""
Celery 任务入口 ──────────────────────────────────────────────

Celery 是同步世界，我们的业务代码是异步的（SQLAlchemy async、LangGraph async）。
所以每个任务都是一个很薄的壳：

    @celery_app.task
    def xxx(...):            # 同步签名，Celery 能调度
        return asyncio.run(_real_async(...))   # 真正的实现在 runner.py

为什么不把 async 逻辑直接写在这里？
- Celery 不理解协程，直接返回 coroutine 会被当作普通对象序列化掉；
- 薄壳让"任务调度"和"业务执行"分离，测试时可以直接 await 业务函数，
  不需要拉起 Celery。

队列划分（对应 celery_app.conf.task_routes）：
- agent_runs   : run_graph / resume_run（重、慢、占模型配额）
- indexing     : index_repository（重 IO）
- evaluations  : run_evaluation
- maintenance  : relay_outbox（轻、高频）
"""

# 启用延迟求值类型注解（PEP 563），允许使用现代联合类型语法且不触发运行时求值开销
from __future__ import annotations

# 标准库 asyncio：用于在 Celery 同步任务壳内创建事件循环并驱动异步协程执行（asyncio.run）
import asyncio
# 导入协程与泛型类型变量，用于给统一异步桥接函数 _run_async 提供精确类型签名
from collections.abc import Coroutine
# 类型标注工具：Any 用于标注 Celery bound task 的 self 及动态返回字典，TypeVar 保持返回类型推导
from typing import Any, TypeVar

# 导入全局 Celery 应用单例，用于通过 @celery_app.task 注册各个分布式任务
from repoforge_worker.celery_app import celery_app

# 泛型返回类型变量，确保 _run_async 保留内部协程的原始返回类型
_T = TypeVar("_T")


def _run_async(coro: Coroutine[Any, Any, _T]) -> _T:
    """
    Celery 同步任务到异步协程的统一安全桥接器。

    为什么不能裸写 `asyncio.run(coro)`？
    在 Celery Worker 中反复调用 `asyncio.run()` 会不断新建并关闭 Event Loop。
    若全局异步引擎中残留了绑定在旧 Loop 上的连接，下一次任务就会报 `RuntimeError: Event loop is closed`。
    本函数在每次协程结束、Event Loop 关闭前统一执行 `await dispose_engine()` 清理连接（与 Worker 的 NullPool 双重兜底）。
    """

    async def _runner() -> _T:
        from repoforge_core.shared.infrastructure.database import dispose_engine

        try:
            return await coro
        finally:
            # 在当前事件循环关闭前释放可能残留的异步连接，确保下次 asyncio.run() 100% 干净
            await dispose_engine()

    return asyncio.run(_runner())

# ═════════════════════════════════════════════════════════════════
# Agent 运行
# ═════════════════════════════════════════════════════════════════


# 注册主图执行任务：
# - name 显式指定全局任务名（与 task_routes 中的 "repoforge.run_graph" 精确匹配，重构文件路径也不会破坏路由）
# - bind=True 将 Celery Task 实例作为第一个参数 self 注入（便于访问 self.request.id 或触发 self.retry）
# - max_retries=2 严格限制重试次数，避免失败任务无限消耗昂贵的 LLM Token 配额
@celery_app.task(name="repoforge.run_graph", bind=True, max_retries=2)
def run_graph(self: Any, run_id: str) -> dict[str, Any]:
    """
    执行一次 Run。

    参数 run_id 是字符串（JSON 序列化友好）。
    重试策略：最多 2 次——因为 Run 本身有 budget，
    无限重试只会把配额烧光。
    """
    # 延迟导入真正执行逻辑：保持 tasks.py 轻量化，缩短 Worker 启动加载路径并规避循环依赖
    from repoforge_worker.runner import execute_run

    # 同步 -> 异步安全桥接：独立事件循环中运行 execute_run，并在循环关闭前释放残留 DB 连接
    return _run_async(execute_run(run_id))


# 注册人工审批恢复任务：
# - 对应 LangGraph 的 interrupt() 暂停后的二次拉起流程
# - max_retries=1 避免审批恢复命令被反复重放导致状态异常
@celery_app.task(name="repoforge.resume_run", bind=True, max_retries=1)
def resume_run(self: Any, run_id: str, decision: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    从审批门恢复执行。

    decision 会被 `interrupt()` 返回给 approval_gate 节点，形如：
        {"approved": true, "reason": "计划没问题"}
    """
    # 延迟导入统一的 Run 执行器（启动与恢复共用同一入口，通过是否传 resume_value 区分）
    from repoforge_worker.runner import execute_run

    # 启动异步恢复流程：若调用方未显式传 decision，则默认兜底为 {"approved": True}
    return _run_async(execute_run(run_id, resume_value=decision or {"approved": True}))


# ═════════════════════════════════════════════════════════════════
# 仓库索引
# ═════════════════════════════════════════════════════════════════


# 注册仓库索引任务：路由到独立的 indexing 队列，避免扫描大量文件阻塞 Agent 运行与 Outbox 中继
@celery_app.task(name="repoforge.index_repository", bind=True, max_retries=1)
def index_repository(self: Any, repository_id: str) -> dict[str, Any]:
    """对仓库建立索引（符号 + 检索块 + 向量）。"""
    # 桥接到同模块内的异步实现函数 _index_repository（单测可直接 await _index_repository，无需启动 Celery）
    return _run_async(_index_repository(repository_id))


# 仓库索引核心异步实现：解析代码符号、切分检索块、生成向量嵌入并持久化到 PostgreSQL / pgvector
async def _index_repository(repository_id: str) -> dict[str, Any]:
    """
    索引一个仓库。

    失败时把 Repository.status 置为 INDEX_FAILED 并保存错误信息，
    这样前端能明确看到"索引挂了"，而不是一直转圈。
    """
    # 延迟导入业务与基础设施依赖，确保只在实际执行索引任务时才加载数据库和模型 SDK
    from uuid import UUID

    # 工厂函数：根据配置创建向量嵌入模型客户端
    from repoforge_core.agents.model_provider import create_embedding_model
    # 核心索引器：负责遍历仓库文件、AST/正则提取符号、文本分块与写入向量
    from repoforge_core.indexing.indexer import RepositoryIndexer
    # 仓库 ORM 模型及状态枚举（如 INDEXING / READY / INDEX_FAILED）
    from repoforge_core.repositories.domain.models import Repository, RepositoryStatus
    # 全局异步 SQLAlchemy 会话工厂
    from repoforge_core.shared.infrastructure.database import AsyncSessionLocal
    # 全局配置单例（读取模型 Provider、维度、超时等参数）
    from repoforge_core.shared.infrastructure.settings import settings

    # 将 JSON 传入的字符串 ID 转为强类型 UUID 对象，用于 ORM 主键查询
    uid = UUID(repository_id)
    # 打开异步数据库会话上下文，退出块时自动归还连接池
    async with AsyncSessionLocal() as session:
        # 按主键查询目标仓库记录
        repository = await session.get(Repository, uid)
        # 幂等与容错防御：若仓库在任务排队期间已被删除，直接返回 missing 状态而非抛异常触发无意义重试
        if repository is None:
            return {"status": "missing", "repository_id": repository_id}

        # 尝试构建向量嵌入模型；允许优雅降级（无 API Key 或 Embedding 服务不可用时退化为纯关键词/符号索引）
        try:
            embedding = create_embedding_model(
                # 解析后的 Embedding 提供商名称（支持与对话模型分开配置）
                settings.resolved_embedding_provider,
                # 嵌入模型名称（如 text-embedding-3-small / bge-m3 等）
                settings.embedding_model,
                # 向量维度（必须与数据库 pgvector 列维度严格一致）
                dim=settings.embedding_dimensions,
                # 对应的 API Key（解析优先读专用 embedding key，否则回退主 key）
                api_key=settings.resolved_embedding_api_key,
                # 自定义网关或兼容接口的 Base URL
                base_url=settings.resolved_embedding_base_url,
                # 单次请求超时时间（秒）
                timeout_seconds=settings.model_timeout_seconds,
                # SDK 内置网络抖动最大重试次数
                max_retries=settings.model_max_retries,
            )
        except Exception:  # noqa: BLE001 - 没有嵌入模型也能索引（只是少向量召回）
            # 降级为 None：RepositoryIndexer 收到 None 时会跳过向量生成，仅保留文件/符号/BM25 检索能力
            embedding = None

        try:
            # 执行全量/增量索引，返回包含文件数、符号数、分块数等指标的统计对象 stats
            stats = await RepositoryIndexer(session, embedding_model=embedding).index(repository)
            # 索引全部完成后统一提交事务，保证仓库索引快照的原子性（要么全更新，要么全回滚）
            await session.commit()
            # 展开统计字典返回，便于 Celery Result Backend 记录与排查
            return {"status": "indexed", "repository_id": repository_id, **stats.to_dict()}
        except Exception as exc:  # noqa: BLE001
            # 关键事务处理：捕获异常后必须先 rollback 清理脏会话状态，否则后续在同一 session 上的查询会报 PendingRollbackError
            await session.rollback()
            # 重新加载仓库对象，把状态明确标记为 INDEX_FAILED，防止前端一直停留在“索引中”假死状态
            repository = await session.get(Repository, uid)
            if repository is not None:
                repository.status = RepositoryStatus.INDEX_FAILED
                # 单独提交失败状态变更
                await session.commit()
            # 返回结构化失败信息（包含异常类名与详情），不向上抛未捕获异常以免反复盲目重试
            return {
                "status": "failed",
                "repository_id": repository_id,
                "error": f"{type(exc).__name__}: {exc}",
            }


# ═════════════════════════════════════════════════════════════════
# 评测
# ═════════════════════════════════════════════════════════════════


# 注册离线评测套件任务：
# - 路由到 evaluations 队列，避免影响线上主流程
# - max_retries=0：评测本身包含多个用例与模型调用，失败应直接暴露并记录结果，不应整套自动重跑
@celery_app.task(name="repoforge.run_evaluation", bind=True, max_retries=0)
def run_evaluation(self: Any, suite_id: str) -> dict[str, Any]:
    """
    运行一个评测套件。

    评测 = 用一组固定任务跑 Agent，再和期望结果比对，
    用于回答"改了这个 prompt，效果是变好还是变差"。
    """
    # 同步外壳桥接到异步评测执行器
    return _run_async(_run_evaluation(suite_id))


# 离线评测异步核心逻辑：根据当前环境自动决定使用“真实端到端执行器”还是“内置轻量/模拟执行器”
async def _run_evaluation(suite_id: str) -> dict[str, Any]:
    # 延迟导入评测相关模块与模型工厂
    from pathlib import Path

    from repoforge_core.agents.model_provider import create_embedding_model, create_model
    # 真实基准仓库端到端执行器：在 benchmark_repo 上真正跑 Agent 并执行断言
    from repoforge_core.evaluations.benchmark_executor import BenchmarkCaseExecutor
    # 评测调度器：负责加载指定 suite_id 下的用例、汇总打分与持久化评测报告
    from repoforge_core.evaluations.runner import EvaluationRunner
    from repoforge_core.shared.infrastructure.settings import settings

    # 默认执行器为 None（EvaluationRunner 在 None 时会回退到默认/模拟执行策略，适配无 Key 的 CI 环境）
    case_executor = None
    # 当配置了真实模型且本地存在 benchmark_repo 时，启用真实端到端评测执行器
    benchmark_repo = Path.cwd() / "benchmark_repo"
    # 判断条件：Provider 不是 "fake"（区分大小写前先 strip+lower）且基准仓库目录真实存在
    if settings.model_provider.strip().lower() != "fake" and benchmark_repo.is_dir():
        # 构造真实对话 LLM 客户端；注意 SecretStr 必须调用 .get_secret_value() 取出明文密钥，防止日志意外打印泄露
        model = create_model(
            settings.model_provider,
            settings.model_name,
            api_key=settings.model_api_key.get_secret_value(),
            base_url=settings.model_base_url,
            timeout_seconds=settings.model_timeout_seconds,
            max_retries=settings.model_max_retries,
        )
        # 尝试初始化嵌入模型，失败时同样优雅降级为 None，确保评测仍可继续
        try:
            embedding = create_embedding_model(
                settings.resolved_embedding_provider,
                settings.embedding_model,
                dim=settings.embedding_dimensions,
                api_key=settings.resolved_embedding_api_key,
                base_url=settings.resolved_embedding_base_url,
            )
        except Exception:  # noqa: BLE001
            embedding = None
        # 装配真实端到端用例执行器，绑定基准仓库路径、对话模型与可选嵌入模型
        case_executor = BenchmarkCaseExecutor(
            repo_root=benchmark_repo,
            model=model,
            embedding_model=embedding,
        )

    # 运行指定评测套件并返回汇总评测指标字典
    return await EvaluationRunner(case_executor=case_executor).run_suite(suite_id)


# ═════════════════════════════════════════════════════════════════
# 发件箱中继（Outbox Relay）
# ═════════════════════════════════════════════════════════════════


# 注册 Transactional Outbox 模式的中继任务：
# 由 celery_app.py 中的 beat_schedule 每 2 秒调度一次，路由到独立的 maintenance 队列以保证低延迟
@celery_app.task(name="repoforge.relay_outbox", bind=True)
def relay_outbox(self: Any) -> dict[str, Any]:
    """
    把 outbox_messages 里未发布的消息投递到 Celery。

    为什么需要它？
    "创建 Run"和"投递 Celery 任务"跨越两个系统（DB 和 Broker），
    无法放进一个原子事务。Outbox 模式把投递动作变成"数据库里的一条待办"，
    由这个定时任务补投，从而做到"至少一次"投递。
    """
    # 延迟导入单次中继扫描函数（负责查库加锁 FOR UPDATE SKIP LOCKED、发 Celery 任务、标记已发布）
    from repoforge_worker.relay import relay_once

    # 在独立事件循环中执行一轮 Outbox 扫描与投递，返回本轮中继条数统计
    return _run_async(relay_once())


# 注册僵死 Run 租约自动回收任务：由 Celery Beat 每 60 秒调度一次，路由到 maintenance 队列
@celery_app.task(name="repoforge.recover_stale_runs", bind=True)
def recover_stale_runs(self: Any) -> dict[str, Any]:
    """扫描并回收租约已过期的僵死 RUNNING 任务（防止 Worker OOM/强杀导致 Run 永久卡死）。"""
    from repoforge_worker.relay import recover_expired_leases

    return _run_async(recover_expired_leases())
