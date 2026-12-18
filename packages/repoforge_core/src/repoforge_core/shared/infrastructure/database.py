"""
Database engine and session factory.

本模块负责配置全局 SQLAlchemy 2.0 异步数据库引擎（`engine`）与异步会话工厂（`AsyncSessionLocal`）。

【生产级数据库连接池关键要点】
1. **API 进程（uvicorn 单一长期事件循环）**：
   - 使用连接池（`pool_size=10`、`max_overflow=20`）复用 TCP 连接；
   - 开启 `pool_pre_ping=True`：借出连接前探活，避免 PostgreSQL 重启或 NAT 超时后的半开连接导致首请求报错；
   - 开启 `pool_recycle=1800`：每 30 分钟主动回收陈旧连接，规避服务端空闲断连。
2. **Celery Worker 进程（同步任务反复调用 `asyncio.run(...)` + prefork 多进程）**：
   - 每次 `asyncio.run()` 会新建并关闭一个独立事件循环；若继续使用常规连接池，归还池中的异步连接仍绑定在已关闭的旧事件循环上，
     下一条任务（如每 2 秒执行一次的 `relay_outbox`）取出该连接会立刻报 `RuntimeError: Event loop is closed`！
   - 因此 Worker 进程初始化时必须调用 `use_null_pool()` 切换为 `NullPool`（每次会话结束即关闭物理连接，且杜绝 fork 子进程继承父进程 socket），
     配合 `dispose_engine()` 彻底根治跨事件循环崩溃问题。
"""

# 启用现代类型提示特性，允许在类型还没完全定义好之前就提前引用它的名字
from __future__ import annotations

# 标准库 os：支持通过环境变量 REPOFORGE_DB_NULL_POOL=1 在启动期直接强制启用 NullPool
import os
# 导入“异步迭代器”类型，用于给 FastAPI 依赖注入函数 get_session 标注返回值类型
from collections.abc import AsyncIterator

# 导入 SQLAlchemy 连接池配置：NullPool 适用于 Celery Worker 多事件循环 / 迁移脚本，避免连接跨 Loop 残留
from sqlalchemy.pool import NullPool
# 从 SQLAlchemy 异步扩展模块中导入核心类型与工厂函数
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

# 从项目的配置模块中导入 settings 对象，里面保存着 PostgreSQL 连接地址（postgresql+psycopg://...）
from repoforge_core.shared.infrastructure.settings import settings


def create_db_engine(*, null_pool: bool = False) -> AsyncEngine:
    """
    构造 SQLAlchemy 异步数据库引擎。

    参数:
        null_pool: True 时使用 `NullPool`（适合 Celery Worker 与短生命周期脚本）；
                   False 时使用标准连接池 + `pool_pre_ping` + `pool_recycle`（适合 FastAPI 长期进程）。
    """
    # 当显式要求或环境变量开启 REPOFORGE_DB_NULL_POOL 时，采用 NullPool 杜绝跨事件循环复用连接
    if null_pool or os.environ.get("REPOFORGE_DB_NULL_POOL", "").strip().lower() in ("1", "true", "yes"):
        return create_async_engine(
            settings.database_url,  # 传入 PostgreSQL 连接地址（psycopg3 异步驱动：postgresql+psycopg://...）
            poolclass=NullPool,     # 每次会话结束立即释放底层连接，天然兼容反复 asyncio.run() 与 fork 子进程
            echo=False,             # 关闭 SQL 控制台回显（排障时按需临时开启）
        )
    return create_async_engine(
        settings.database_url,  # 传入 PostgreSQL 连接地址（postgresql+psycopg://用户名:密码@地址/库名）
        pool_size=10,           # 连接池常驻连接数：维持 10 条热连接待命，省去反复 TCP/TLS 握手开销
        max_overflow=20,        # 最大溢出连接数：流量突发时允许额外创建 20 条应急连接（峰值上限 30）
        pool_pre_ping=True,     # 借出连接前自动轻量探活，防止 DB 重启或空闲断连引发首请求失败
        pool_recycle=1800,      # 连接最长存活 30 分钟后主动回收重建，规避数据库/网关空闲超时切断
        echo=False,             # 生产默认不打印底层 SQL，避免日志膨胀
    )


# 1. 创建全局异步数据库引擎（默认适配 FastAPI 单事件循环连接池；Worker 启动后会切换为 NullPool）
engine: AsyncEngine = create_db_engine()

# 2. 创建异步会话工厂（用来在每次收到请求/执行短事务时生产一个新的独立 AsyncSession）
AsyncSessionLocal = async_sessionmaker(
    engine,                  # 绑定当前数据库引擎
    class_=AsyncSession,     # 指定生产出来的会话类型为异步会话 AsyncSession
    expire_on_commit=False,  # 提交事务后不使 ORM 属性失效，避免异步环境下读取属性触发隐式懒加载报错
)


def use_null_pool() -> AsyncEngine:
    """
    将全局 `engine` 与 `AsyncSessionLocal` 原地切换为 `NullPool` 模式。

    关键设计：通过 `AsyncSessionLocal.configure(bind=new_engine)` 原地更新已有会话工厂的绑定，
    确保所有已经 `from ... import AsyncSessionLocal` 的模块都能无缝切换到新的 NullPool 引擎！
    """
    global engine
    # 若当前引擎已经采用 NullPool，则直接复用（但仍为新 fork 子进程创建干净引擎由调用方控制）
    new_engine = create_db_engine(null_pool=True)
    engine = new_engine
    # 原地重绑会话工厂，避免已导入 AsyncSessionLocal 的调用方仍指向旧连接池
    AsyncSessionLocal.configure(bind=new_engine)
    return new_engine


async def dispose_engine() -> None:
    """异步释放当前全局引擎持有的全部底层连接（供应用停机或独立 asyncio.run 收尾调用）。"""
    await engine.dispose()


# 3. 定义 FastAPI 依赖注入函数（每个 HTTP 请求操作数据库时领取一个独立异步会话）
async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency that yields an async session."""
    # 调用会话工厂创建一个新的独立会话 session，并用 async with 自动管理其生命周期
    async with AsyncSessionLocal() as session:
        try:
            # 将 session 交给路由处理器执行增删改查；请求结束后回到 finally 收尾
            yield session
        finally:
            # 无论请求成功还是抛异常，始终关闭会话并归还连接池
            await session.close()
