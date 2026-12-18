"""
Unit of Work pattern for transactional consistency.

工作单元模式（Unit of Work，简称 UoW，DDD 与企业应用架构经典模式）：
用于在应用服务层（Application Layer）统一管理单次用例的数据库事务边界。

为什么不让每个 Repository 方法自己 commit（校招高频架构题）？
- 一个业务用例往往跨越多个 Repository 写操作（例如：创建 Run + 写入 OutboxMessage + 记录初始 RunEvent）；
- 如果每个 Repository 各自 commit，中间某一步失败就会产生"部分提交"的脏数据；
- 通过 `async with UnitOfWork(session) as uow:` 包裹整个用例：
  * 代码块正常退出 → 自动（或显式）一次性 commit，保证原子性（Atomicity）
  * 代码块内抛出任何异常 → 自动 rollback，所有写操作全部撤销
"""

# 延迟求值类型注解
from __future__ import annotations

# TracebackType 用于为 __aexit__ 的异常栈参数 exc_tb 提供精确标准类型注解
from types import TracebackType
# Self（Python 3.11+）表示当前类及其子类自身类型，使 __aenter__ 在继承场景下也能正确推导返回类型
from typing import Self

# SQLAlchemy 2.0 异步数据库会话对象，封装底层数据库连接与事务控制
from sqlalchemy.ext.asyncio import AsyncSession


class UnitOfWork:
    """管理单个数据库事务生命周期的异步上下文管理器。"""

    def __init__(self, session: AsyncSession):
        # 持有本次事务绑定的异步 SQLAlchemy Session（由外部依赖注入，便于在请求级共享会话）
        self.session = session
        # 内部状态标志：记录是否已经显式提交，防止 __aexit__ 重复调用 commit()
        self._committed = False

    async def __aenter__(self) -> Self:
        """进入 `async with UnitOfWork(session) as uow:` 代码块时调用，返回自身实例。"""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """
        退出 `async with` 代码块时自动执行事务收尾（提交或回滚）。

        注意返回值类型为 None（等价于不抑制异常）：发生异常回滚后，原异常会继续向外抛出给调用方/全局异常处理器。
        """
        # 情况 1：上下文块内发生了未捕获异常（exc_type 不为 None）→ 必须回滚事务，确保数据一致性
        if exc_type is not None:
            await self.session.rollback()
        # 情况 2：上下文块正常执行完毕，且业务代码尚未手动调用 commit() → 自动提交事务
        elif not self._committed:
            await self.session.commit()
            # 标记已提交，保持内部状态一致
            self._committed = True

    async def commit(self) -> None:
        """显式提前提交当前事务（例如需要在退出上下文前就确保变更落库并释放锁）。"""
        # 将当前 Session 中暂存的所有变更刷入数据库并提交事务
        await self.session.commit()
        # 记录已提交，避免 __aexit__ 退出时再次提交
        self._committed = True

    async def rollback(self) -> None:
        """显式回滚当前事务，撤销本次事务中尚未提交的所有数据库变更。"""
        await self.session.rollback()
