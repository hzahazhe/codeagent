"""
Checkpoint 租约与并发控制（Lease & Concurrency）──────────────────

对应设计文档 §20.2（并发控制）和 §20.3（幂等）。

问题：同一个 Run 不允许被多个 Worker 同时执行（§5.1 可靠性第 4 条）。
如果没有租约，两个 Worker 可能同时拿到同一个 QUEUED 状态的 Run，
都去跑，导致重复执行、副作用翻倍、状态互相覆盖（经典的分布式脑裂/并发竞争问题）。

方案（§20.2，校招分布式系统高频考点：租约 + 乐观锁 CAS）：
- Run 由一个 Worker 持有**短期租约**（lease），带 TTL 到期时间，避免 Worker 宕机后产生永久死锁；
- Worker 定期**续租**（renew / 心跳），证明自己还活着；
- 租约过期后，其他 Worker 可以**恢复**（recover）并接管这个 Run，实现故障自愈；
- 更新租约/Checkpoint 时使用**乐观锁版本号（version）**做 CAS（Compare-And-Swap）；
- 冲突时返回失败并由调用方重新加载，绝不覆盖较新状态。

架构亮点（依赖倒置 / 六边形架构）：
本模块实现租约的**纯领域逻辑**（纯 Python，无外部 IO），具体的数据库读写
和时钟获取全部通过回调注入（`load` / `save` / `now`），不耦合 SQLAlchemy Session，
使得单元测试可以 100% 确定性地模拟时钟推进与并发 CAS 冲突。

数据模型（§20.2 的租约字段）：
- lease_owner：持有租约的 Worker ID
- lease_expires_at：租约到期时间
- version：乐观锁版本号（已存在于 Run ORM，每次成功写库自增 1）

关键语义：
- acquire：只有无租约 或 租约已过期 时才能获得租约；
- renew：只有当前持有者才能续租（防止别的 Worker 抢占后又被原主错误续期）；
- release：只有持有者能释放（无租约时幂等成功）；
- recover：租约过期后可被其他 Worker 安全接管。
"""

# 延迟求值类型注解，使类型标注更简洁
from __future__ import annotations

# 标准库 time 模块，用于提供默认的 Unix epoch 秒级时间戳（time.time）
import time
# Callable 用于为依赖注入的 load/save/now 回调函数编写精确的签名类型标注
from collections.abc import Callable
# dataclass(frozen=True) 用于定义不可变的值对象（Lease 快照与 LeaseResult 结果）
from dataclasses import dataclass
# Any 用于描述回调函数传入/返回的通用状态字典值类型
from typing import Any


# frozen=True：租约快照是某一时刻的状态视图，设为不可变对象防止调用方意外篡改
@dataclass(frozen=True)
class Lease:
    """
    一个 Run 的租约快照值对象。

    - owner：当前持有租约的 Worker 标识（如 "worker-host1-pid123"）
    - expires_at：到期时间（Unix epoch 秒，浮点数）
    - version：乐观锁版本号（每次成功变更递增 1，类比 Fencing Token 思路）
    """

    # 租约持有者标识
    owner: str
    # 租约过期时间戳（秒）
    expires_at: float
    # 当前快照对应的乐观锁版本号
    version: int

    def is_expired(self, now: float | None = None) -> bool:
        """判断租约在给定时刻（默认当前系统时间）是否已过期。"""
        # 采用 >= 边界判定：一旦到达或超过 expires_at 即视为过期（支持注入 now 便于确定性单测）
        return (now or time.time()) >= self.expires_at

    def time_remaining(self, now: float | None = None) -> float:
        """计算租约剩余有效秒数，若已过期则下限截断为 0.0。"""
        # 用 max(0.0, ...) 保证返回值非负，便于调用方直接计算下次续租睡眠间隔
        return max(0.0, self.expires_at - (now or time.time()))


# 不可变结果对象（Result Pattern）：用显式 ok/reason 代替异常表达常规的并发抢锁失败，控制流更清晰
@dataclass(frozen=True)
class LeaseResult:
    """一次租约操作（acquire/renew/release/recover）的执行结果。"""

    # 操作是否成功
    ok: bool
    # 成功时携带最新租约快照；失败时为 None
    lease: Lease | None = None
    # 失败时携带人类可读的原因说明（如被他人持有、乐观锁冲突）；成功时为 None
    reason: str | None = None


class RunLeaseManager:
    """
    租约管理器：封装 acquire / renew / release / recover 的领域规则。

    DB 读写与时间源通过三个回调注入（依赖倒置原则 DIP）：
    - `load`：加载当前租约状态（返回包含 owner, expires_at, version 的字典，或 None）
    - `save`：持久化新租约（底层 SQL 类似 `UPDATE runs SET ... , version = version + 1 WHERE id = ? AND version = expected_version`，
      若受影响行数为 0 说明发生并发修改，返回 False）
    - `now`：当前时间源（可注入假时钟，单测无需真实 sleep）

    注意：`save` 负责原子乐观锁判定——传入 expected_version，若数据库里
    的 version 已变，则返回 False（表示并发冲突，调用方需重新加载再决策）。
    """

    def __init__(
        self,
        load: Callable[[], dict[str, Any] | None],
        save: Callable[[int, dict[str, Any]], bool],
        lease_ttl_seconds: float = 60.0,
        now: Callable[[], float] | None = None,
    ) -> None:
        # 注入状态读取回调
        self.load = load
        # 注入带乐观锁校验的状态保存回调：(expected_version, new_state) -> 是否写入成功
        self.save = save
        # 每次获取或续租授予的有效期（默认 60 秒；过短会增加续租开销，过长会拉长宕机恢复时间）
        self.lease_ttl_seconds = lease_ttl_seconds
        # 注入时间函数，未提供时默认使用系统墙钟 time.time
        self._now = now or time.time

    # ── 操作 ────────────────────────────────────────────

    def acquire(self, worker_id: str) -> LeaseResult:
        """
        尝试获取租约。

        成功条件：当前无租约，或现有租约已过期（§20.2 租约过期可恢复），且乐观锁写入成功。
        """
        # 1. 获取当前时间戳
        now = self._now()
        # 2. 从持久化层读取当前租约状态（包含 owner、expires_at、version）
        current = self.load()

        # 3. 若已有记录，检查是否存在尚未过期的活跃租约
        if current is not None:
            owner = current.get("owner")
            expires_at = current.get("expires_at", 0.0)
            version = current.get("version", 1)
            # 若存在持有者且到期时间仍严格大于当前时间，说明租约仍在有效期内
            if owner and expires_at > now:
                # 有活跃租约，且不是自己持有 → 直接拒绝（防止并发双跑）
                return LeaseResult(ok=False, reason=f"租约被 {owner} 持有")

        # 4. 无活跃租约（首次获取或旧租约已过期）→ 读取当前版本号作为 CAS 期望值
        version = (current or {}).get("version", 1)
        # 组装待写入的新租约载荷，到期时间设为 now + TTL
        new_lease = {
            "owner": worker_id,
            "expires_at": now + self.lease_ttl_seconds,
        }
        # 5. 执行乐观锁更新（CAS）：只有数据库中 version 仍等于读取时的 version 才会成功
        if self.save(version, new_lease):
            # 写入成功，返回包含新版本号（version + 1）的租约快照
            return LeaseResult(
                ok=True,
                lease=Lease(
                    owner=worker_id,
                    expires_at=new_lease["expires_at"],
                    version=version + 1,
                ),
            )
        # 6. 乐观锁冲突：说明在 load() 和 save() 之间已有另一个 Worker 抢先拿到了租约
        return LeaseResult(ok=False, reason="乐观锁冲突，请重试")

    def renew(self, worker_id: str) -> LeaseResult:
        """
        续租（心跳保活）。只有当前持有者能续租（§20.2 Worker 定期续租）。

        为什么必须校验 owner == worker_id？
        假设 Worker A 发生长时间 GC STW 暂停导致租约过期，Worker B 接管了租约；
        当 Worker A 恢复后发起续租，若不校验 owner 就会把 Worker B 的租约覆盖掉，引发脑裂。
        """
        # 1. 获取当前时间并加载最新租约状态
        now = self._now()
        current = self.load()
        # 若记录不存在，无法续租
        if current is None:
            return LeaseResult(ok=False, reason="无租约可续")

        # 2. 校验持有者身份：必须仍是当前 worker_id 才允许延长租期
        owner = current.get("owner")
        if owner != worker_id:
            return LeaseResult(ok=False, reason=f"租约已被 {owner} 持有，无法续租")

        # 3. 构造续期后的租约状态（在当前时刻基础上重新延展一个完整 TTL）
        version = current.get("version", 1)
        new_lease = {
            "owner": worker_id,
            "expires_at": now + self.lease_ttl_seconds,
        }
        # 4. 乐观锁持久化，防止在校验与写入窗口期被恰好过期抢占
        if self.save(version, new_lease):
            return LeaseResult(
                ok=True,
                lease=Lease(
                    owner=worker_id, expires_at=new_lease["expires_at"], version=version + 1
                ),
            )
        # 写入期间版本号已变，说明租约状态被并发修改，返回冲突
        return LeaseResult(ok=False, reason="乐观锁冲突")

    def release(self, worker_id: str) -> LeaseResult:
        """
        释放租约。只有持有者能释放（任务正常完成或优雅退出时调用，避免等待 TTL 自然过期）。
        """
        # 1. 加载当前租约状态
        current = self.load()
        # 若已无租约记录，按幂等语义直接返回成功
        if current is None:
            return LeaseResult(ok=True)  # 已无租约，幂等成功

        # 2. 归属校验：仅当无 owner（已释放）或 owner 就是自己时允许释放，防止误释放他人持有的租约
        owner = current.get("owner")
        if owner and owner != worker_id:
            return LeaseResult(ok=False, reason=f"租约由 {owner} 持有，不能由 {worker_id} 释放")

        # 3. 将 owner 清空为 None、expires_at 归零并通过乐观锁落库
        version = current.get("version", 1)
        if self.save(version, {"owner": None, "expires_at": 0.0}):
            return LeaseResult(ok=True, lease=Lease(owner="", expires_at=0.0, version=version + 1))
        # 若并发期间版本被修改，返回乐观锁冲突
        return LeaseResult(ok=False, reason="乐观锁冲突")

    def recover(self, worker_id: str) -> LeaseResult:
        """
        接管已过期的租约（§20.2 租约过期后其他 Worker 可恢复，防止僵尸任务卡死）。
        """
        # 1. 获取当前时间并加载租约状态
        now = self._now()
        current = self.load()
        # 若根本没有租约记录，说明不是"待恢复"场景
        if current is None:
            return LeaseResult(ok=False, reason="无租约可恢复")

        # 2. 显式前置校验：如果原持有者租约尚未过期，严禁强行接管
        owner = current.get("owner")
        expires_at = current.get("expires_at", 0.0)
        if owner and expires_at > now:
            # 租约仍活跃，不能接管
            return LeaseResult(ok=False, reason=f"租约仍由 {owner} 持有，尚未过期")

        # 3. 确认已过期后，复用 acquire() 的 CAS 逻辑完成安全接管（多 Worker 同时恢复时只有一个能赢）
        return self.acquire(worker_id)

    # ── 辅助 ────────────────────────────────────────────

    @staticmethod
    def default_lease_ttl() -> float:
        """默认租约时长（秒），供外部调度器或配置模块统一引用。"""
        return 60.0


# ═════════════════════════════════════════════════════════════════
# 幂等键（§20.3）
# ═════════════════════════════════════════════════════════════════


def idempotency_key(run_id: str, step_id: str, tool_call_id: str) -> str:
    """
    计算副作用工具的幂等键（§20.3）。

    设计原因（分布式"至少一次投递"下的幂等保障）：
    当 Worker 宕机后另一 Worker 接管 Run 重放检查点时，同一个工具调用可能被再次触发。
    通过三元组 (run_id, step_id, tool_call_id) 拼接确定性幂等键，
    执行层可据此查询该调用是否已成功落地，避免重复写文件、重复发请求或重复扣费。

    格式：idempotency_key = run_id:step_id:tool_call_id
    """
    # 使用冒号分隔三段唯一上下文标识，可读性强且各段语义清晰
    return f"{run_id}:{step_id}:{tool_call_id}"
