"""
Alembic 环境配置 ──────────────────────────────────────────────

Alembic 是 SQLAlchemy 官方数据库迁移工具。
它能自动比较 ORM 模型（代码中的表定义）和实际数据库之间的差异，
并生成升级/降级 SQL 脚本。

工作流程:
1. 开发者在代码中修改 ORM 模型
2. 运行 `alembic revision --autogenerate -m "描述"`
3. Alembic 自动生成迁移脚本
4. 运行 `alembic upgrade head` 应用到数据库

关键配置:
- target_metadata: 指向包含所有 ORM 模型定义的 metadata
- create_async_engine: 使用异步引擎连接 PostgreSQL
"""

import asyncio

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine

from repoforge_core.shared.infrastructure.orm_metadata import metadata
from repoforge_core.shared.infrastructure.settings import settings

# Alembic Config 实例（由 alembic.ini 配置）
config = context.config

# 目标 metadata —— 包含所有 ORM 表定义
# Alembic 会比较这个 metadata 和数据库的当前状态
target_metadata = metadata


def run_migrations_offline() -> None:
    """
    离线模式运行迁移（不连接数据库）。

    适用于: CI/CD 环境，或你想先审查生成的 SQL。
    只会生成 SQL 脚本，不会实际执行。
    """
    url = settings.database_url
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    """
    在线模式运行迁移（连接真实数据库）。

    使用异步引擎连接 PostgreSQL，比较 metadata 和数据库，
    自动执行升级 SQL。
    """
    connectable = create_async_engine(
        settings.database_url,
        poolclass=pool.NullPool,  # 迁移时不需要连接池
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def do_run_migrations(connection) -> None:
    """
    在同步上下文中执行迁移。

    run_sync() 方法将异步连接转换为同步连接，
    因为 Alembic 的迁移引擎本身是同步的。
    """
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        # 指定所需的扩展，Alembic 不能自动检测
        include_schemas=True,
        # 在比较时排除某些表（如第三方库的表）
        # version_table="alembic_version",
    )

    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
