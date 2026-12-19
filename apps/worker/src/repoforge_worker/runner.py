"""
Run 执行器 ────────────────────────────────────────────────────

这个模块是"任务真正被执行"的地方。它把各个部件串起来：

    DB 里的 Run
      ↓ 读取任务、仓库（+ 消费者幂等守卫）
    准备隔离工作区（git clone --no-hardlinks）
      ↓
    组装 GraphServices（模型 / 工具执行器 / 四路混合检索+Reranker / 分层记忆 / 事件发射器）
      ↓
    LangGraph 按图执行（带 Postgres Checkpointer 持久化）
      ↓ 每个节点发事件 → 写 run_events + Redis
    人工审批 → interrupt 暂停 → 状态变 waiting_approval
      ↓ 用户批准后 Command(resume=...)
    继续执行 → 最终 succeeded / failed

设计要点：

**① 状态迁移必须合法**
不允许 `queued → succeeded` 这种跳跃。所有迁移都过 RunStateMachine，
非法迁移会抛错，避免"状态错乱但没人发现"。

**② 失败也要留下证据**
任何异常都会写一条 `run.failed` 事件（带 traceback 摘要），
并把 Run 置为 failed。用户永远能看到"为什么挂了"。

**③ 取消是协作式的**
在开始前和结束后检查 `cancel_requested_at`，不会硬杀进程——
硬杀会让工作区停在半路，反而更脏。
"""

from __future__ import annotations  # 启用延迟求值类型注解

import asyncio  # 异步后台任务（用于 Run 执行期定期续租心跳）
import json  # 序列化结构化产物（计划、测试/审查/验证报告）落盘
import os  # 读取进程 PID，构造当前 Worker 租约持有者标识
import socket  # 读取主机名，与 PID 拼接为全局可区分的 lease_owner
import traceback  # 捕获异常完整堆栈摘要写入 run.failed 便于线上排查
from contextlib import asynccontextmanager, suppress  # 异步上下文管理与清理期异常抑制
from datetime import UTC, datetime, timedelta  # UTC 时间戳与租约过期时间计算
from pathlib import Path  # 跨平台本地文件路径处理
from typing import Any  # 通用类型注解
from uuid import UUID  # 强类型 UUID 主键解析

from repoforge_core.agents.model_provider import create_embedding_model, create_model  # 模型工厂：统一按配置实例化 Fake/真实 OpenAI 兼容模型
from repoforge_core.graphrag.code_graph import build_code_graph  # AST 确定性代码知识图谱构建器
from repoforge_core.graphs.langgraph_impl import GraphServices, compile_graph_for_task  # 依赖注入容器与 LangGraph 编排图工厂
from repoforge_core.memory.retrieval import MemoryPromoter, MemoryRetriever  # L4 长期记忆检索器与受控晋升器
from repoforge_core.repositories.domain.models import Repository  # 仓库 ORM 模型
from repoforge_core.retrieval.engine import HybridRetrievalEngine  # 四路混合检索引擎（FTS + Vector + Symbol + Graph）
from repoforge_core.retrieval.reranker import CodeAwareReranker  # 二阶段代码感知重排器
from repoforge_core.runs.domain import RunStateMachine  # Run 状态机合法性守卫（定义允许的状态转移图）
from repoforge_core.runs.lease import Lease  # 租约领域值对象（统一判定租约是否过期）
from repoforge_core.runs.orm_models import Run, RunStatus, Task  # 核心数据库 ORM 模型
from repoforge_core.shared.infrastructure.database import AsyncSessionLocal  # 异步 SQLAlchemy 会话工厂
from repoforge_core.shared.infrastructure.settings import settings  # 全局环境变量配置对象
from repoforge_core.tools.builtin import create_executor  # 沙箱内置工具执行器工厂
from sqlalchemy import and_, or_, select, update  # SQLAlchemy 查询与原子条件更新（CAS）构造器

from repoforge_worker.events import RunEventPublisher  # 双写事件发布器（写 Postgres run_events + 推 Redis 频道）
from repoforge_worker.workspace import prepare_workspace  # 隔离工作区准备器（git clone --no-hardlinks 防污染原仓）

# 模块级幂等标记：LangGraph 的 checkpoint 表只需要在当前 Worker 进程初始化一次，避免每次 Run 都执行建表 DDL
_checkpoint_ready = False
# 单次 Run 的短期租约时长（180 秒，由后台心跳每 60 秒续租，既支持数十分钟长任务又能在 Worker 宕机后 3 分钟内自动接管）
_LEASE_TTL_SECONDS = 180
# 租约续租心跳间隔（秒），为 TTL 的 1/3，留出两次容错窗口
_LEASE_RENEW_INTERVAL_SECONDS = 60
# 审批单默认有效期（24 小时），防止陈旧审批在代码仓演化后被误批
_APPROVAL_TTL_HOURS = 24


def _worker_lease_owner() -> str:
    """生成当前 Worker 进程的唯一租约持有者标识（主机名 + PID）。"""
    return f"{socket.gethostname()}:{os.getpid()}"[:128]


class _ScopedRetrieval:
    """
    短事务检索代理：每次执行 `search()` 时才按需借用独立 AsyncSession，查完立即归还连接池。

    为什么不能在 `execute_run()` 顶层开一条 Session 包住整个 `graph.ainvoke()`？
    因为一次完整 Run 耗时数分钟（LLM 网络等待 + pytest 执行），长占数据库连接会迅速耗尽连接池，
    且中间任意一次 DB 异常都可能导致同一 Session 进入 PendingRollbackError 污染后续节点。
    """

    def __init__(self, *, graph_retriever: Any, reranker: Any) -> None:
        self._graph_retriever = graph_retriever
        self._reranker = reranker

    async def search(self, request: Any, trace: Any = None) -> list[Any]:
        async with AsyncSessionLocal() as session:
            engine = HybridRetrievalEngine(
                session=session,
                embedding_model=_embedding(),
                graph_retriever=self._graph_retriever,
                reranker=self._reranker,
            )
            return await engine.search(request, trace)


class _ScopedMemoryRetriever:
    """短事务 L4 长期记忆检索代理：仅在检索窗口内借用连接，查完并更新命中统计后立即释放。"""

    async def search(self, query: Any) -> Any:
        async with AsyncSessionLocal() as session:
            retriever = MemoryRetriever(session=session, embedder=_embedding())
            return await retriever.search(query)


class _ScopedMemoryPromoter:
    """短事务 L4 长期记忆晋升代理：在 `finalize` 沉淀经验时开启独立短事务，避免受前序会话状态影响。"""

    async def propose_and_promote(self, *args: Any, **kwargs: Any) -> Any:
        async with AsyncSessionLocal() as session:
            promoter = MemoryPromoter(session=session, embedder=_embedding())
            return await promoter.propose_and_promote(*args, **kwargs)


async def execute_run(run_id: str, resume_value: Any = None) -> dict[str, Any]:
    """
    执行（或恢复）一次 Run 的主入口函数（由 Celery 任务 `run_graph` / `resume_run` 调用）。

    参数:
        run_id:       Run 的 UUID 字符串
        resume_value: 恢复时传给 LangGraph `interrupt()` 的审批/恢复载荷；None 表示首次从头执行
    """
    uid = UUID(run_id)  # 将字符串主键转为标准 UUID 对象

    # ── 1. 读取上下文与消费者幂等守卫 ──────────────────────────
    async with AsyncSessionLocal() as session:  # 短事务读取元数据并校验执行前提
        run = await session.get(Run, uid)  # 查询目标 Run 记录
        if run is None:  # Run 不存在（例如已被删除或传入脏 ID）直接安全返回
            return {"status": "missing", "run_id": run_id}

        # 消费者幂等保护（与 Outbox Relay 的“至少一次投递”配对，是分布式异步系统的标配护栏）：
        # 1) 已处于终态（succeeded/failed/cancelled）的 Run 绝不重复执行；
        # 2) 首次执行（resume_value is None）若处于 RUNNING 但其租约已过期（Worker 崩溃遗留），允许接管恢复；
        #    若仍处于有效租约期内或非 QUEUED，说明已被其他活跃 Worker 领跑，直接幂等跳过；
        # 3) 恢复执行（resume_value is not None）若不在 waiting_approval 状态，忽略重复唤醒消息。
        from repoforge_core.runs.domain import RunStatus as DomainStatus

        current_status = DomainStatus(
            run.status.value if hasattr(run.status, "value") else str(run.status)
        )
        if RunStateMachine.is_terminal(current_status):  # 守卫 1：终态短路
            return {"status": "already_terminal", "run_id": run_id, "run_status": current_status.value}

        # 借助 runs/lease.py 领域对象判断现有租约是否已超时失效（仅当 lease_expires_at 明确过期时才视为可接管）
        stale_running = False
        if (
            resume_value is None
            and current_status == DomainStatus.RUNNING
            and getattr(run, "lease_expires_at", None) is not None
        ):
            lease_snap = Lease(
                owner=str(getattr(run, "lease_owner", "") or ""),
                expires_at=run.lease_expires_at.timestamp(),
                version=int(getattr(run, "version", 1) or 1),
            )
            stale_running = lease_snap.is_expired()

        if resume_value is None and current_status != DomainStatus.QUEUED and not stale_running:  # 守卫 2：防重复领跑
            return {"status": "already_started", "run_id": run_id, "run_status": current_status.value}
        if resume_value is not None and current_status != DomainStatus.WAITING_APPROVAL:  # 守卫 3：防非法恢复
            return {
                "status": "not_waiting_approval",
                "run_id": run_id,
                "run_status": current_status.value,
            }

        task = await session.get(Task, run.task_id)  # 加载关联的 Task（含任务类型与用户需求描述）
        if task is None:  # 关联任务丢失，安全中止
            return {"status": "missing_task", "run_id": run_id}
        repository = await session.get(Repository, task.repository_id)  # 加载关联代码仓库配置

        # 提取字符串化的任务类型（code_question / bug_fix / small_feature 等）
        task_type = (
            task.task_type.value if hasattr(task.task_type, "value") else str(task.task_type)
        )
        objective = task.request  # 用户的原始任务描述
        base_revision = run.base_revision  # 基线 Git Commit / 分支，确保隔离工作区检出精确版本
        # 复用已有 LangGraph thread_id（恢复审批时必须与暂停时完全一致才能接上 Checkpoint）
        thread_id = run.langgraph_thread_id or str(run.id)
        if not run.langgraph_thread_id:  # 首次执行时持久化 thread_id 绑定关系
            run.langgraph_thread_id = thread_id
            await session.commit()

    publisher = RunEventPublisher(AsyncSessionLocal, uid)  # 初始化该 Run 专属的事件发布器
    mcp_client: Any = None  # 若配置了外部 MCP Server，持有其客户端实例以便在 finally 中彻底回收子进程/连接
    heartbeat_task: asyncio.Task[None] | None = None  # 后台租约心跳续租协程句柄，finally 中必取消
    lease_owner = _worker_lease_owner()  # 当前 Worker 进程的唯一租约持有者标识
    usage: dict[str, int] = {"tokens_used": 0, "tool_calls_made": 0}  # 实时累计本次执行的 Token 与工具调用次数

    async def emit(event: Any) -> None:
        """
        包装事件发射器（装饰器模式）：向数据库/Redis 转发事件的同时，实时统计用量指标。

        注意：只有 `tool.completed` 才计入一次真实工具调用，
        避免把 `node.*` 事件中的附加字段重复统计。
        """
        event_type = str(getattr(event, "event_type", ""))  # 提取事件类型名
        payload = getattr(event, "payload", {}) or {}  # 提取事件载荷字典
        if event_type == "tool.completed":  # 每完成一次工具调用，工具计数 +1
            usage["tool_calls_made"] += 1
        inner = payload.get("usage")  # 检查节点完成事件中携带的 LLM 用量字典
        if isinstance(inner, dict):
            usage["tokens_used"] += int(inner.get("tokens_used", 0) or 0)  # 累加 Token 消耗
        await publisher.emit(event)  # 转发写入 Postgres run_events 并推送 Redis SSE 频道

    try:  # 全局异常兜底块：保证 Worker 绝不会静默挂掉，任何崩溃都会落盘 run.failed
        # ── 2. 原子 CAS 抢占状态与租约（queued / waiting_approval / 过期僵死 running -> running）──
        # 用单条数据库原子条件更新消除双 Worker 并发领跑窗口，同时递增乐观锁 version 并写入短期租约。
        expected_status = RunStatus.QUEUED if resume_value is None else RunStatus.WAITING_APPROVAL
        claimed = await _claim_run(
            uid,
            expected_status=expected_status,
            lease_owner=lease_owner,
            allow_stale_takeover=(resume_value is None),
        )
        if not claimed:
            return {
                "status": "already_claimed",
                "run_id": run_id,
                "expected_status": expected_status.value,
            }
        # 启动后台租约续租心跳：每隔 60 秒原子延长 lease_expires_at，证明本 Worker 存活
        heartbeat_task = asyncio.create_task(
            _lease_heartbeat_loop(uid, lease_owner),
            name=f"lease-heartbeat-{uid}",
        )

        if resume_value is None:  # 首次启动路径
            await publisher.emit_raw(  # 发射启动事件，通知前端时间线开始渲染
                "run.started",
                {
                    "task_type": task_type,
                    "objective": objective[:500],  # 截断超长需求，防止事件表膨胀
                    "graph_key": f"{task_type}_v1",
                    "thread_id": thread_id,
                },
            )
        else:  # 人工审批通过/拒绝后的恢复路径
            await publisher.emit_raw("run.resumed", {"decision": resume_value})  # 记录恢复与审批决定事件

        # 协作式取消检查点：若用户在排队期间已点击取消，优雅退出而非强杀进程
        if await _is_cancelled(uid):
            await publisher.emit_raw("run.cancelled", {"reason": "user_requested"})
            await _transition(uid, RunStatus.CANCELLED)
            return {"status": "cancelled", "run_id": run_id}

        if repository is None:  # 仓库元数据缺失，抛出明确异常进入失败兜底逻辑
            raise RuntimeError("任务关联的仓库不存在")

        # ── 3. 准备隔离执行环境与模型客户端 ────────────────────
        if task_type == "code_question":
            # 代码问答为纯只读场景：跳过磁盘 clone 开销，直接以 read_only=True 挂载原仓库（物理阻断所有写工具）
            root = Path(repository.source_path)
            executor = create_executor(root, read_only=True)
        else:
            # 改代码类任务：先用 git clone --no-hardlinks 复制隔离工作区，确保沙箱内修改绝不污染宿主原仓
            root = await prepare_workspace(repository.source_path, str(uid), base_revision)
            executor = create_executor(root, read_only=False)

        # 按全局配置实例化对话模型（支持 fake 本地演示或任意 OpenAI 兼容真实大模型）
        model = create_model(
            settings.model_provider,
            settings.model_name,
            api_key=settings.model_api_key.get_secret_value(),
            base_url=settings.model_base_url,
            timeout_seconds=settings.model_timeout_seconds,
            max_retries=settings.model_max_retries,
        )

        # ── 4. 组装图谱、四路混合检索、分层记忆与 GraphServices ────
        # 基于工作区源码确定性构建 AST Code GraphRAG（零 LLM 抽取消耗，亚毫秒级），
        # 作为 HybridRetrievalEngine 的第四路召回（RecallSource.GRAPH）参与 RRF 融合。
        try:
            graph_retriever, _graph_stats = build_code_graph(root, repository_id=repository.id)
        except Exception:  # noqa: BLE001 - 建图失败自动降级为三路检索（FTS+Vector+Symbol），不影响主流程
            graph_retriever = None

        # 使用短事务代理而非长活 Session：仅在节点真正查库/写记忆的毫秒级窗口借用数据库连接，
        # 彻底避免在数分钟的 LLM 推理与 pytest 执行期间死占数据库连接池。
        retrieval = _ScopedRetrieval(
            graph_retriever=graph_retriever,
            reranker=CodeAwareReranker(),
        )
        memory = _ScopedMemoryRetriever()
        memory_promoter = _ScopedMemoryPromoter()

        # 若配置了外部 MCP Server（REPOFORGE_MCP_SERVERS_JSON），发现并绑定不可变能力快照到本次 Run
        from repoforge_core.tools.registry import ToolRegistry

        tool_registry = ToolRegistry()
        mcp_client, mcp_tool_names, bound_executor = await _attach_mcp_tools(
            tool_registry, executor
        )
        # 将全部外部依赖注入 GraphServices，使 LangGraph 节点保持纯业务编排
        services = GraphServices(
            model=model,
            tool_executor=bound_executor,
            emit=emit,
            retrieval=retrieval,
            memory=memory,
            memory_promoter=memory_promoter,
            repository_id=str(repository.id),
            repo_root=str(root),  # 供节点加载 L2 声明式规则（REPOFORGE.md / .repoforge/rules/*.md）与校验路径存在性
            require_approval=_require_approval(task_type),  # 改代码默认开启 HITL 审批门，问答自动免审
            tool_registry=tool_registry,
            mcp_tool_names=mcp_tool_names,
        )

        # 构造 LangGraph 初始状态字典
        initial_state = _initial_state(
            run_id=str(uid),
            task=task,
            task_type=task_type,
            objective=objective,
            repository_id=str(repository.id),
        )

        # ── 5. 挂载 Postgres Checkpointer 并驱动 LangGraph 执行 ──
        async with _checkpointer() as saver:  # Durable Execution 核心：每步状态自动落库，支持断点续跑与审批挂起
            graph = compile_graph_for_task(services, task_type, checkpointer=saver)  # 编译对应任务类型的编排图
            config = {"configurable": {"thread_id": thread_id}, "recursion_limit": 60}  # 绑定线程 ID 与最大步数防死循环

            if resume_value is None:  # 首次执行：传入初始状态从 START 节点开跑
                await graph.ainvoke(initial_state, config)
            else:  # 审批恢复：通过 Command(resume=...) 唤醒上次被 interrupt() 冻结的审批门节点
                from langgraph.types import Command

                await graph.ainvoke(Command(resume=resume_value), config)

            snapshot = await graph.aget_state(config)  # 读取执行停止/完成后的最新状态快照

        # ── 6. 判断执行结果：是挂起在人工审批门，还是已走到终点 ──
        interrupts = _collect_interrupts(snapshot)  # 检查快照中是否存在未决的 LangGraph interrupt
        if interrupts:  # 命中审批门暂停！
            state = snapshot.values if snapshot else {}  # 提取暂停时刻的完整图状态（含 implementation_plan）
            approval_id = await _create_pending_approval(uid, state)  # 在 approvals 表写入待审记录供前端展示
            await _transition(uid, RunStatus.WAITING_APPROVAL)  # 将 Run 状态迁入等待审批
            await publisher.emit_raw(  # 通知前端弹出审批卡片
                "run.waiting_approval",
                {
                    "interrupts": interrupts,
                    "thread_id": thread_id,
                    "approval_id": approval_id,
                },
            )
            await _update_usage(uid, usage)  # 持久化截至暂停前的累计用量
            return {
                "status": "waiting_approval",
                "run_id": run_id,
                "interrupts": interrupts,
                "approval_id": approval_id,
            }

        state = snapshot.values if snapshot else {}  # 读取最终图状态
        final_status = str(state.get("status", "failed"))  # 取出节点写入的终态标记
        succeeded = final_status == "completed"  # 仅当验证通过且状态为 completed 才视为成功

        # ── 7. 落盘大体积产物（Plan/Patch/测试报告）并收尾 ───────
        await _persist_artifacts(uid, state)

        if succeeded:  # 成功收尾分支
            await publisher.emit_raw(
                "run.completed",
                {
                    "verdict": (state.get("verification_report") or {}).get("verdict", "pass"),
                    "files_changed": len(
                        (state.get("code_changes") or {}).get("files_modified") or []
                    ),
                    "usage": usage,
                },
            )
            await _transition(uid, RunStatus.SUCCEEDED)  # 状态迁至终态 SUCCEEDED
            await _update_usage(uid, usage)  # 回写最终用量
            return {"status": "succeeded", "run_id": run_id, "usage": usage}

        # 业务未通过（例如审批被拒、达到最大 Repair 轮数仍未过测试、验证器否决等）
        error = state.get("error_message") or "运行未通过验证"
        await publisher.emit_raw("run.failed", {"error": error, "usage": usage})
        await _transition(uid, RunStatus.FAILED, error=error)
        await _update_usage(uid, usage)
        return {"status": "failed", "run_id": run_id, "error": error}

    except Exception as exc:  # noqa: BLE001 - Worker 必须兜住全部未预料异常，绝不让任务卡死在 RUNNING
        detail = f"{type(exc).__name__}: {exc}"  # 格式化精简异常摘要
        try:
            await publisher.emit_raw(
                "run.failed",
                {"error": detail, "traceback": traceback.format_exc()[-2000:], "usage": usage},  # 保留堆栈末尾 2000 字
            )
            await _transition(uid, RunStatus.FAILED, error=detail, force=True)  # force=True 强制落终态防止僵死
            await _update_usage(uid, usage)
        except Exception:  # noqa: BLE001 - 极端情况下连 DB 都不可用，吞掉二次异常防止掩盖原返回值
            pass
        return {"status": "failed", "run_id": run_id, "error": detail}

    finally:
        if heartbeat_task is not None:  # 退出前立即停止后台租约心跳，防止任务结束后继续续租
            heartbeat_task.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat_task
        if mcp_client is not None:  # 无论成功、挂起还是异常，始终关闭外部 MCP 子进程/HTTP 连接池防泄漏
            try:
                await mcp_client.close()
            except Exception:  # noqa: BLE001
                pass
        await publisher.close()  # 无论成功、挂起还是异常，始终关闭事件发布器的 Redis 连接防止泄漏


# ═════════════════════════════════════════════════════════════════
# 内部辅助函数
# ═════════════════════════════════════════════════════════════════


def _require_approval(task_type: str) -> bool:
    """
    判断当前任务类型是否需要开启人工审批门（HITL）。

    代码问答是纯只读操作，无需打断用户；
    所有改代码类任务必须先审计划再动手——这是产品的核心安全承诺。
    """
    return task_type != "code_question"


def _initial_state(
    run_id: str,
    task: Task,
    task_type: str,
    objective: str,
    repository_id: str,
) -> dict[str, Any]:
    """构造 LangGraph 的初始状态字典（严格遵循 State 只存轻量字段与引用的原则）。"""
    return {
        "run_id": run_id,  # 本次运行 ID
        "task_id": str(task.id),  # 关联任务 ID
        "repository_id": repository_id,  # 关联仓库 ID
        "objective": objective,  # 任务目标描述
        "task_type": task_type,  # 任务类型
        "status": "running",  # 初始运行状态
        "repair_count": 0,  # 自动修复循环计数归零
        "plan_attempt": 0,  # 计划重试计数归零
        "context_hits": [],  # 检索上下文占位
    }


def _embedding() -> Any:
    """按全局配置创建嵌入模型（支持 fake 或真实 OpenAI 兼容 Embedding 接口）。"""
    try:
        return create_embedding_model(
            settings.resolved_embedding_provider,  # 自动解析独立的 embedding_provider 或复用 model_provider
            settings.embedding_model,
            dim=settings.embedding_dimensions,
            api_key=settings.resolved_embedding_api_key,
            base_url=settings.resolved_embedding_base_url,
            timeout_seconds=settings.model_timeout_seconds,
            max_retries=settings.model_max_retries,
        )
    except Exception:  # noqa: BLE001 - 嵌入模型初始化失败时优雅降级为 None（仅关闭向量路，其余三路照常工作）
        return None


async def _attach_mcp_tools(
    tool_registry: Any,
    base_executor: Any,
) -> tuple[Any, tuple[str, ...], Any]:
    """
    若环境变量 `REPOFORGE_MCP_SERVERS_JSON` 配置了外部 MCP Server，
    通过 `MCPToolBridge` 完成能力发现、不可变快照绑定与组合执行器包装；
    配置为空或任一外部 Server 建连失败时优雅降级，绝不阻断核心内置工具主链路。
    """
    raw_cfg = (settings.mcp_servers_json or "").strip()
    if not raw_cfg:
        return None, (), base_executor

    try:
        from repoforge_core.mcp.client import (
            MCPClientManager,
            MCPServerRegistry,
            MCPToolBridge,
            load_mcp_configs_from_json,
        )

        configs = load_mcp_configs_from_json(raw_cfg)
        if not configs:
            return None, (), base_executor

        mcp_registry = MCPServerRegistry(configs)
        mcp_client = MCPClientManager(mcp_registry)
        bridge = MCPToolBridge(mcp_client, tool_registry)
        registered = await bridge.discover_and_bind()
        if not registered:
            await mcp_client.close()
            return None, (), base_executor
        return mcp_client, tuple(registered), bridge.wrap_executor(base_executor)
    except Exception:  # noqa: BLE001 - 外部 MCP 故障不影响内置工作流主链路
        return None, (), base_executor


def _collect_interrupts(snapshot: Any) -> list[Any]:
    """从 LangGraph 状态快照中提取全部挂起中的 interrupt 载荷（兼容不同 LangGraph 小版本字段位置）。"""
    if snapshot is None:
        return []
    found: list[Any] = []
    top = getattr(snapshot, "interrupts", None)  # 兼容顶层 interrupts 属性
    if top:
        found.extend(list(top))
    for task in getattr(snapshot, "tasks", ()) or ():  # 遍历每个挂起子任务上的 interrupts
        interrupts = getattr(task, "interrupts", None)
        if interrupts:
            found.extend(list(interrupts))
    # LangGraph 的 Interrupt 包装对象本身不可 JSON 序列化，只提取其中的业务字典 `.value`
    return [getattr(i, "value", i) for i in found]


@asynccontextmanager
async def _checkpointer() -> Any:
    """
    LangGraph 的 PostgreSQL Checkpointer（异步上下文管理器）。

    每次执行节点都会把最新 State 持久化到 Postgres，因此：
    1. 人工审批可以挂起几小时甚至几天，Worker 重启后依然能精准恢复；
    2. 进程意外崩溃时可从最近成功的节点续跑（Durable Execution）。
    """
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    # AsyncPostgresSaver 底层使用原生 psycopg3 libpq 连接串，需去掉 SQLAlchemy 方言前缀 "+psycopg"
    url = settings.database_url.replace("postgresql+psycopg://", "postgresql://")

    global _checkpoint_ready
    async with AsyncPostgresSaver.from_conn_string(url) as saver:  # 建立异步连接池上下文
        if not _checkpoint_ready:
            # 幂等初始化 checkpoint 元数据表（整个 Worker 进程生命周期只跑一次）
            await saver.setup()
            _checkpoint_ready = True
        yield saver  # 将就绪的 Checkpointer 交给外层 compile_graph_for_task 使用


async def _create_pending_approval(run_id: UUID, state: dict[str, Any]) -> str | None:
    """
    在审批门暂停时，往 `approvals` 表写入一条 `PENDING` 记录供前端展示。

    为什么由 Worker 写而不是 API 层提前写？
    因为只有图实际运行到 `interrupt()` 时才确定真正需要审批且拿到了完整的 `implementation_plan`。

    `action_hash` 固定使用 `{run_id}:plan`：
    1. 天然幂等去重（同一个 Run 的计划审批只会存在一条记录）；
    2. 动态 Re-plan 再次进入审批门时，复用该记录并将其重置为 PENDING，与 API 审批接口严丝合缝对齐。
    """
    from repoforge_core.runs.orm_models import Approval, ApprovalStatus

    plan = state.get("implementation_plan") or {}  # 取出刚通过 plan_verifier 校验的修改计划
    files = [  # 提取计划声明修改的所有目标文件路径，供审批人一眼核对影响范围
        str(change.get("path"))
        for change in (plan.get("changes") or [])
        if isinstance(change, dict) and change.get("path")
    ]
    action_hash = f"{run_id}:plan"  # 确定性审批业务键
    expires_at = datetime.now(UTC) + timedelta(hours=_APPROVAL_TTL_HOURS)  # 审批单 24 小时有效期，防陈旧误批

    async with AsyncSessionLocal() as session:
        existing = (
            await session.execute(select(Approval).where(Approval.action_hash == action_hash))
        ).scalar_one_or_none()

        if existing is not None:
            # 重试或动态 Re-plan 再次触发审批门：复用旧记录并重置决策字段与过期时间，避免表内堆积幽灵记录
            existing.status = ApprovalStatus.PENDING
            existing.decided_at = None
            existing.decided_by = None
            existing.decision_reason = None
            existing.expires_at = expires_at
            existing.scope_json = {"files": files, "summary": plan.get("summary", "")}
            await session.commit()
            return str(existing.id)

        # 首次进入审批门：按修改文件数量动态标注风险等级（>3 个文件自动标为 high）
        approval = Approval(
            run_id=run_id,
            action_hash=action_hash,
            action_description=f"批准修改计划（{len(files)} 个文件）",
            risk_level="medium" if len(files) <= 3 else "high",
            status=ApprovalStatus.PENDING,
            requested_by="planning_agent",
            scope_json={"files": files, "summary": plan.get("summary", "")},
            expires_at=expires_at,
        )
        session.add(approval)
        await session.commit()
        return str(approval.id)


async def _claim_run(
    run_id: UUID,
    *,
    expected_status: RunStatus,
    lease_owner: str,
    lease_ttl_seconds: int = _LEASE_TTL_SECONDS,
    allow_stale_takeover: bool = False,
) -> bool:
    """
    原子 CAS 抢占 Run 执行权与租约（杜绝双 Worker 并发领跑同一个 Run，同时支持过期租约接管）。

    - 正常场景：仅当 `status == expected_status` 时原子切为 `RUNNING` 并递增 `version`；
    - 故障恢复场景（`allow_stale_takeover=True`）：若原 Worker 宕机导致 `status == RUNNING` 且
      `lease_expires_at <= now`，允许新 Worker 通过同一条原子 `UPDATE ... RETURNING id` 安全接管。
    """
    now = datetime.now(UTC)
    expires_at = now + timedelta(seconds=lease_ttl_seconds)
    status_cond: Any = Run.status == expected_status
    if allow_stale_takeover:
        status_cond = or_(
            Run.status == expected_status,
            and_(
                Run.status == RunStatus.RUNNING,
                Run.lease_expires_at.is_not(None),
                Run.lease_expires_at <= now,
            ),
        )
    async with AsyncSessionLocal() as session:
        stmt = (
            update(Run)
            .where(Run.id == run_id, status_cond)
            .values(
                status=RunStatus.RUNNING,
                version=Run.version + 1,
                lease_owner=lease_owner,
                lease_expires_at=expires_at,
                updated_at=now,
            )
            .returning(Run.id)
        )
        claimed_id = (await session.execute(stmt)).scalar_one_or_none()
        await session.commit()
        return claimed_id is not None


async def _renew_run_lease(
    run_id: UUID,
    lease_owner: str,
    *,
    lease_ttl_seconds: int = _LEASE_TTL_SECONDS,
) -> bool:
    """单次原子续租：仅当 `lease_owner` 仍为当前 Worker 且 `status == RUNNING` 时延长租期（防脑裂覆盖）。"""
    now = datetime.now(UTC)
    next_expires = now + timedelta(seconds=lease_ttl_seconds)
    async with AsyncSessionLocal() as session:
        stmt = (
            update(Run)
            .where(
                Run.id == run_id,
                Run.status == RunStatus.RUNNING,
                Run.lease_owner == lease_owner,
            )
            .values(lease_expires_at=next_expires, updated_at=now)
            .returning(Run.id)
        )
        renewed = (await session.execute(stmt)).scalar_one_or_none()
        await session.commit()
        return renewed is not None


async def _lease_heartbeat_loop(
    run_id: UUID,
    lease_owner: str,
    *,
    interval_seconds: float = _LEASE_RENEW_INTERVAL_SECONDS,
) -> None:
    """后台租约续租循环：每隔 `interval_seconds` 刷新一次 `lease_expires_at`，续租失权或异常时安全退出。"""
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            ok = await _renew_run_lease(run_id, lease_owner)
            if not ok:  # Run 已离开 RUNNING 态或租约已被其他 Worker 接管，停止继续续租
                return
        except Exception:  # noqa: BLE001 - 单次续租网络抖动不拖垮主业务，下个周期继续尝试
            continue


async def _transition(
    run_id: UUID,
    target: RunStatus,
    error: str | None = None,
    force: bool = False,
) -> None:
    """
    执行数据库 Run 状态迁移（受 `RunStateMachine` 合法性约束保护），并维护乐观锁版本与租约释放。

    force=True 仅用于全局异常处理兜底：此时即使状态机认为非常规转移，也要强行落为 FAILED 避免僵死。
    """
    from repoforge_core.runs.domain import RunStatus as DomainStatus

    async with AsyncSessionLocal() as session:
        run = await session.get(Run, run_id)
        if run is None:
            return
        current = DomainStatus(run.status.value)
        target_domain = DomainStatus(target.value)
        if not force and not RunStateMachine.can_transition(current, target_domain):
            # 非法状态迁移直接忽略（例如终态后又收到迟到的状态更新），保护状态一致性
            return
        run.status = target  # 更新状态枚举
        run.version = int(run.version or 1) + 1  # 递增乐观锁版本号
        if target is not RunStatus.RUNNING:
            # 离开 RUNNING 态（挂起等待审批、完成、失败或取消）时主动释放 Worker 租约
            run.lease_owner = None
            run.lease_expires_at = None
        if error is not None:  # 失败时记录错误信息
            run.error_message = error
        if target is RunStatus.SUCCEEDED:  # 成功时清空可能残留的旧错误信息
            run.error_message = None
        await session.commit()


async def _update_usage(run_id: UUID, usage: dict[str, int]) -> None:
    """将累计 Token 与工具调用次数合并写回 Run 表（供前端看板实时展示成本）。"""
    async with AsyncSessionLocal() as session:
        run = await session.get(Run, run_id)
        if run is None:
            return
        merged = dict(run.usage or {})  # 保留已有扩展统计字段，增量覆盖本次统计
        merged.update(usage)
        merged["updated_at"] = datetime.now(UTC).isoformat()  # 记录最后刷新时间
        run.usage = merged
        await session.commit()


async def _is_cancelled(run_id: UUID) -> bool:
    """检查用户是否已通过取消接口设置了 `cancel_requested_at` 协作式取消标记。"""
    async with AsyncSessionLocal() as session:
        run = await session.get(Run, run_id)
        return bool(run and run.cancel_requested_at is not None)


async def _persist_artifacts(run_id: UUID, state: dict[str, Any]) -> None:
    """
    将执行产物（计划、Git Patch、测试/审查/验证报告）写入本地制品目录并在 `artifacts` 表登记元数据。

    为什么产物要“内容放磁盘/对象存储 + 数据库只存索引与 SHA-256”？
    因为完整 Patch 与日志可达几十 KB 甚至数 MB，直接塞进 `run_events` 表会导致数据库体积与 I/O 迅速恶化。
    """
    from repoforge_core.runs.orm_models import Artifact

    # 收集 5 类标准审计产物
    candidates = {
        "plan": json.dumps(state.get("implementation_plan") or {}, ensure_ascii=False),
        "patch": (state.get("code_changes") or {}).get("diff") or "",
        "test_report": json.dumps(state.get("test_result") or {}, ensure_ascii=False),
        "review_report": json.dumps(state.get("review_result") or {}, ensure_ascii=False),
        "verifier_report": json.dumps(state.get("verification_report") or {}, ensure_ascii=False),
    }

    root = Path(settings.artifact_root) / str(run_id)  # 每个 Run 独占独立子目录，防止文件名碰撞
    root.mkdir(parents=True, exist_ok=True)

    async with AsyncSessionLocal() as session:
        for artifact_type, content in candidates.items():
            if not content or content in ("{}", "null"):  # 跳过空产物，避免污染产物列表
                continue
            import hashlib

            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()  # 计算内容完整性校验摘要
            path = root / f"{artifact_type}.txt"  # 构造落盘文件路径
            path.write_text(content, encoding="utf-8")  # 持久化正文到磁盘
            uri = str(path.relative_to(Path(settings.artifact_root))).replace("\\", "/")
            size_bytes = len(content.encode("utf-8"))
            # 幂等 upsert：若审批恢复/重试再次落盘同名产物，原地更新元数据，杜绝表内重复行导致查询 500
            existing = (
                await session.execute(
                    select(Artifact)
                    .where(Artifact.run_id == run_id, Artifact.artifact_type == artifact_type)
                    .order_by(Artifact.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if existing is not None:
                existing.uri = uri
                existing.sha256 = digest
                existing.size_bytes = size_bytes
                existing.attributes = {"mime": "text/plain"}
            else:
                session.add(  # 写入数据库索引行，供 API 按 URI 与哈希提供下载/核验
                    Artifact(
                        run_id=run_id,
                        artifact_type=artifact_type,
                        uri=uri,
                        sha256=digest,
                        size_bytes=size_bytes,
                        attributes={"mime": "text/plain"},
                    )
                )
        await session.commit()  # 批量提交全部产物索引
