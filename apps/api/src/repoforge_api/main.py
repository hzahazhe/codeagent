"""
FastAPI 应用入口 ──────────────────────────────────────────────

职责只有三件事：
1. 装配路由（repositories / tasks / runs / approvals / evaluations / agents / memories / threads）
2. 配置 CORS（前端在 5173 端口开发，要跨域）
3. 提供健康检查（/api/health 活着，/api/readiness 能干活）

为什么健康检查要分两个？（校招高频考点：Kubernetes 探针机制）
- `/api/health`（存活探针 livenessProbe）：只检查进程是否还能响应请求，不查外部依赖；
- `/api/readiness`（就绪探针 readinessProbe）：检查 PostgreSQL、Redis 等核心依赖是否连通，
  任一不可用时返回 HTTP 503，让负载均衡器/K8s Service 暂时摘除该实例流量。
如果混成一个，K8s 会在数据库短暂抖动时把所有 Web 实例全杀掉重启——引发雪崩效应，越重启越糟。
"""

# 启用 PEP 563 延迟类型注解求值：注解会以字符串形式保存，避免循环导入并支持更现代的类型写法
from __future__ import annotations

# asyncio 提供异步超时控制（asyncio.timeout），防止健康检查在依赖假死时无限挂起
import asyncio
# AsyncIterator 用于给异步上下文管理器 lifespan 声明准确的返回类型
from collections.abc import AsyncIterator
# asynccontextmanager 装饰器把异步生成器函数转成 FastAPI 所需的 lifespan 上下文管理器
from contextlib import asynccontextmanager

# FastAPI 核心应用类；Response 用于在就绪探针降级时动态修改 HTTP 状态码（如改为 503）
from fastapi import FastAPI, Response
# CORSMiddleware 处理浏览器跨域预检（OPTIONS）与响应头（Access-Control-Allow-*）
from fastapi.middleware.cors import CORSMiddleware
# AsyncSessionLocal 是异步数据库会话工厂；engine 是全局 SQLAlchemy 异步连接池引擎
from repoforge_core.shared.infrastructure.database import AsyncSessionLocal, engine
# settings 封装环境变量配置（如运行环境、前端源地址、Redis URL、模型提供方）
from repoforge_core.shared.infrastructure.settings import settings
# text 用于构造安全的原生 SQL 文本语句（例如 SELECT 1 心跳探活）
from sqlalchemy import text

# 导入所有业务子路由模块，由入口统一装配（模块化拆分，避免 main.py 臃肿）
from repoforge_api.routes import (
    agents,        # Agent Profile 配置查询路由
    approvals,     # 人机审批（Human-in-the-loop）路由
    evaluations,   # 评测集运行与结果查询路由
    memories,      # 长期记忆查询与反馈路由
    repositories,  # 仓库注册、重索引与混合检索路由
    runs,          # Agent 运行状态、事件流与控制路由
    tasks,         # 任务管理与触发运行路由
    threads,       # 会话与消息路由
)


# 使用 FastAPI 推荐的 lifespan 钩子替代已废弃的 @app.on_event("startup"/"shutdown")
@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """应用启动 / 关闭时的一次性生命周期钩子（资源初始化与优雅停机）。"""
    # 启动阶段：这里不做自动建表（生产 Schema 变更必须由 Alembic 迁移工具受控执行），只做轻量自检
    # yield 之前是启动逻辑，yield 之后是应用收到 SIGTERM/SIGINT 退出时的清理逻辑
    yield
    # 关闭阶段：显式释放 SQLAlchemy 异步连接池中的所有数据库连接，避免单元测试或 uvicorn 热重载时连接泄漏
    await engine.dispose()


# 创建全局 FastAPI ASGI 应用实例，同时自动生成 OpenAPI 文档（/docs 与 /redoc）
app = FastAPI(
    title="RepoForge API",  # OpenAPI 文档标题
    version="0.1.0",  # API 版本号
    description="安全、可恢复、可评测的软件工程 Agent 平台",  # OpenAPI 文档简介
    lifespan=lifespan,  # 绑定上面定义的生命周期上下文管理器
)

# ── 路由装配 ────────────────────────────────────────────────
# 通过 include_router 将各领域路由按前缀挂载到主应用，实现高内聚、低耦合
app.include_router(repositories.router)  # 挂载 /api/v1/repositories
app.include_router(tasks.router)         # 挂载 /api/v1/tasks
app.include_router(runs.router)          # 挂载 /api/v1/runs
app.include_router(approvals.router)     # 挂载 /api/v1/approvals
app.include_router(evaluations.router)   # 挂载 /api/v1/evaluations
app.include_router(agents.router)        # 挂载 /api/v1/agents
app.include_router(memories.router)      # 挂载 /api/v1/memories
app.include_router(threads.router)       # 挂载 /api/v1/threads

# ── CORS（跨域资源共享）─────────────────────────────────────
# 开发期前端运行在 http://localhost:5173，后端在 8000 端口，协议/域名/端口任一不同即触发浏览器同源策略拦截。
# 面试考点：CORS 规范禁止 allow_credentials=True 与 allow_origins=["*"] 同时使用，
# 浏览器会直接拒收响应，因此必须从配置中读取精确的前端 origin（生产环境改为真实前端域名）。
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.web_origin],  # 允许跨域访问的精确来源白名单
    allow_credentials=True,               # 允许浏览器携带 Cookie / Authorization 凭据
    allow_methods=["*"],                  # 允许所有 HTTP 方法（GET/POST/PUT/PATCH/DELETE/OPTIONS）
    allow_headers=["*"],                  # 允许客户端发送任意自定义请求头
)


# 注册存活探针接口，路径不在 /api/v1 下，属于基础设施运维端点
@app.get("/api/health")
async def health_check() -> dict[str, str]:
    """存活探针（Liveness Probe）：只要进程事件循环能正常响应就说明实例存活。"""
    # 不访问 DB/Redis，保证低延迟且不受下游故障连带影响，同时返回当前运行环境便于排查
    return {"status": "healthy", "env": settings.env}


# 注册就绪探针接口；注入 FastAPI 的 Response 对象以便按检查结果动态设置 HTTP 状态码
@app.get("/api/readiness")
async def readiness_check(response: Response) -> dict[str, object]:
    """
    就绪探针（Readiness Probe）：检查 PostgreSQL 与 Redis 连通性。

    任一核心依赖不可用时返回 HTTP 503（符合 K8s readinessProbe 规范），
    防止流量继续打到不健康的实例上；恢复后探针返回 200，实例自动重新接入流量。
    """
    # 记录各项依赖的探测结果，便于运维与前端直观排查是哪个组件异常
    checks: dict[str, object] = {}
    # 总体健康标志，初始假设健康，任一核心依赖失败即置为 False
    healthy = True

    # 1. 检查 PostgreSQL 数据库连通性
    try:
        # 必须加超时保护（3 秒）：若数据库网络黑洞/死锁，探针不能一直卡住占满 worker 协程
        async with asyncio.timeout(3):
            # 从异步会话工厂借用一个短生命周期会话，退出 async with 时自动归还连接到连接池
            async with AsyncSessionLocal() as session:
                # 执行最轻量的 SELECT 1 探活查询，不依赖任何业务表是否存在
                await session.execute(text("SELECT 1"))
        # 查询成功，标记数据库状态正常
        checks["database"] = "ok"
    except Exception as exc:  # noqa: BLE001
        # 故意捕获广义 Exception：探针接口绝不能因底层异常（超时/连接拒绝/鉴权失败）直接 500 崩溃
        # 只暴露异常类名而非完整堆栈或连接串，避免泄露数据库密码等敏感信息
        checks["database"] = f"error: {type(exc).__name__}"
        # 标记实例整体为非就绪
        healthy = False

    # 2. 检查 Redis（Celery 消息代理 / 缓存）连通性
    try:
        # 函数内延迟导入 redis.asyncio：避免在仅导入 main.py 或无 Redis 环境的轻量测试中强耦合报错
        import redis.asyncio as aioredis

        # 设置 2 秒超时保护，快速失败（Fail Fast）
        async with asyncio.timeout(2):
            # 根据配置中的 redis_url 创建异步 Redis 客户端
            client = aioredis.from_url(settings.redis_url)
            try:
                # 发送 PING 命令验证 Redis 服务端可达且响应正常
                await client.ping()
            finally:
                # 无论 ping 成功还是抛异常，都必须在 finally 中关闭客户端释放 TCP 连接
                await client.aclose()
        # PING 成功，标记 Redis 状态正常
        checks["redis"] = "ok"
    except Exception as exc:  # noqa: BLE001
        # 同样只记录异常类型名并降级，不向外部暴露敏感连接信息
        checks["redis"] = f"error: {type(exc).__name__}"
        # 标记实例整体为非就绪
        healthy = False

    # 附加当前配置的模型提供方（如 openai / anthropic / mock），作为诊断元信息（不在此处发真实 LLM 请求以免产生费用）
    checks["model_provider"] = settings.model_provider
    # 若任一核心依赖失败，将 HTTP 响应状态码改为 503 Service Unavailable
    if not healthy:
        response.status_code = 503
    # 返回统一结构化状态：全部正常为 ready（200），任一异常为 degraded（503）
    return {"status": "ready" if healthy else "degraded", "checks": checks}
