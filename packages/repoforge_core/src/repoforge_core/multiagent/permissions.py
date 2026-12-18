"""
多智能体的权限继承与预算层级 ─────────────────────────────────────

对应设计文档 §14.12（预算控制）和 §14.13（权限继承）。

两条核心铁律：

1. **权限继承是"交集"，不是"并集"**（§14.13）：

   ```
   有效权限 = 用户权限
             ∩ 项目权限
             ∩ 父 Run 权限
             ∩ Agent Profile 权限
             ∩ 当前 Task 权限
             ∩ Tool/MCP Policy
   ```

   委派永远不能扩大权限。Coordinator 可以减少子任务权限，
   但不能授予自己原本没有的权限。

2. **预算层级是"Reservation"，不是"直接改余额"**（§14.12）：

   ```
   Root Run 总预算
     ├── Agent 预算
   │     └── Task 预算
   └── 共享工具和 MCP 调用预算
   ```

   Coordinator 的"分配预算"实际创建子 Reservation，不能直接修改
   Root Run 余额。子任务预算总和不能超过 Root Run 剩余预算。

【校招/面试学习要点】
1. 安全模型——单调衰减（Monotonic Attenuation）与默认拒绝（Deny by Default）：
   - 权限多层求交集保证“每下放一层，权限只能不变或收窄，绝不膨胀”（防提权 / Privilege Escalation）；
   - 当传入层列表为空时，返回空 `PermissionScope(tools=frozenset(), write_allowed=False)`，即默认无任何权限。
2. 可审计性（Auditability）：
   - `EffectivePermissions` 不仅保存交集结果 `result`，还保存各原始层的拷贝 `layers`，
     排障或安全审计时可精准定位“某个工具到底是被哪一层策略裁剪掉的”。
3. 分布式/层级配额控制——Reservation（预留/冻结）模式：
   - 类似于支付系统的“资金预授权冻结”：先为子任务预留配额并扣减父级可分配池，
     防止并发委派多个子任务时发生超卖（Over-commit）；
   - 同时显式划出 `synthesis_reserve`（汇总预留），确保所有子任务结束后 Coordinator 仍有足够预算做最终总结。
"""

# 启用 PEP 563 延迟类型注解求值，支持方法内直接返回类自身类型（如 PermissionScope）
from __future__ import annotations

# dataclass 用于声明轻量数据模型；field(default_factory=...) 用于安全初始化可变默认容器
from dataclasses import dataclass, field
# Any 用于序列化字典的值类型标注
from typing import Any


# frozen=True 保证权限快照一经创建就不可变，避免在多层传递或审计保存期间被意外篡改
@dataclass(frozen=True)
class PermissionScope:
    """
    一组权限（工具白名单 + 是否允许写文件）。

    这是"权限集合"的不可变快照。多个 scope 做交集时，取工具白名单
    的交集、以及"写文件"的 AND。
    """

    # 允许调用的工具名称白名单；使用不可变 frozenset 既防修改，又支持 O(min(len(a), len(b))) 集合交集运算 `&`
    tools: frozenset[str] = frozenset()
    # 是否允许修改/写入文件；默认 False 贯彻“默认拒绝（Deny by Default）”安全原则
    write_allowed: bool = False

    def intersect(self, other: PermissionScope) -> PermissionScope:
        """求两个权限集合的交集（§14.13）。"""
        return PermissionScope(
            # 工具白名单取集合交集：只有两层都允许的工具才保留
            tools=self.tools & other.tools,
            # 写权限取逻辑与（AND）：任意一层禁止写文件，结果即禁止写文件
            write_allowed=self.write_allowed and other.write_allowed,
        )

    def to_dict(self) -> dict[str, Any]:
        """导出为 JSON 兼容字典，用于日志记录、前端展示与权限审计。"""
        return {
            # frozenset 无固定顺序且不能直接 JSON 序列化，这里转为排序后的 list 保证输出确定性
            "tools": sorted(self.tools),
            # 导出是否允许写文件的布尔标志
            "write_allowed": self.write_allowed,
        }


@dataclass
class EffectivePermissions:
    """
    子 Agent 的有效权限 = 多层 scope 的交集（§14.13）。

    `layers` 保留每一层，便于审计"某个工具到底是被哪一层削掉的"。
    """

    # 经过全部层级求交集后最终生效的权限快照
    result: PermissionScope
    # 参与计算的各层权限明细（键为层名，如 "user"/"project"/"profile"，值为该层快照）
    layers: dict[str, PermissionScope] = field(default_factory=dict)

    def allows_tool(self, tool_name: str) -> bool:
        """判断最终有效权限是否允许调用指定工具（基于 frozenset 的 O(1) 哈希查找）。"""
        return tool_name in self.result.tools

    def allows_write(self) -> bool:
        """判断最终有效权限是否允许执行文件写入操作。"""
        return self.result.write_allowed


def resolve_effective_permissions(layers: dict[str, PermissionScope]) -> EffectivePermissions:
    """
    计算多层权限的交集。

    参数 `layers` 是一个有序字典：层名 → 权限集合。层序建议按
    §14.13 的顺序传入：user → project → parent_run → profile → task → policy。

    结果 = 所有层的交集。任意一层禁止写文件，结果就禁止写文件。
    """
    # 边界条件：如果未传入任何权限层，遵循“默认拒绝”原则，返回空工具集且禁止写入
    if not layers:
        return EffectivePermissions(result=PermissionScope())

    # 累乘式求交集：以第一层为初值，依次与后续各层做 intersect（集合交集满足结合律与交换律）
    result = None
    for scope in layers.values():
        # 第一层直接赋给 result，从第二层起不断与 result 取交集（权限单调收敛）
        result = scope if result is None else result.intersect(scope)

    # 运行期防御断言 + 静态类型收窄（Type Narrowing）：上方已排除空 dict，因此此处 result 必非 None
    assert result is not None
    # 使用 dict(layers) 创建浅拷贝保存审计快照，防止调用方后续修改原字典污染历史记录
    return EffectivePermissions(result=result, layers=dict(layers))


# ═════════════════════════════════════════════════════════════════
# 预算层级（Reservation）
# ═════════════════════════════════════════════════════════════════


@dataclass
class BudgetView:
    """
    子 Agent 持有的只读预算视图（§14.12）。

    多智能体层只持有只读 `BudgetView`，不能维护独立余额。
    `remaining` 由父级通过 Reservation 扣减后下发。
    """

    # 分配给当前视角的总预算额度（如 Token 数或通用预算单位）
    total: int = 0
    # 当前剩余可用预算额度（由父级账本同步下发）
    remaining: int = 0

    @property
    def used(self) -> int:
        """动态计算已消耗预算（派生属性，避免额外存储 `used` 字段引发数据不一致）。"""
        return self.total - self.remaining


@dataclass
class BudgetReservation:
    """
    一次预算预留（Reservation）。

    Coordinator 给子任务"分配预算"时创建 Reservation，而不是直接改
    Root Run 余额。Reservation 成功后，父级剩余预算相应减少。
    """

    # 该笔预留预算绑定的子任务唯一标识
    task_id: str
    # 最初为该子任务预留的总额度（不可变基线，用于统计 total_reserved）
    amount: int
    # 该子任务当前尚未消耗完的剩余额度
    remaining: int
    # 预留记录是否仍处于激活状态（便于后续扩展释放/回收机制）
    active: bool = True

    def consume(self, n: int) -> int:
        """消耗 n 个预算单位，返回实际消耗（不超过剩余）。"""
        # 钳位保护（Clamping）：实际扣减量不会超过当前 remaining，防止剩余额度变成负数
        take = min(n, self.remaining)
        # 从本次预留的剩余额度中扣除实际消耗量
        self.remaining -= take
        # 将实际成功扣减的数量返回给调用方记账
        return take

    def exhausted(self) -> bool:
        """判断该笔预留预算是否已耗尽（<= 0 即视为耗尽）。"""
        return self.remaining <= 0


@dataclass
class BudgetLedger:
    """
    多智能体层的预算账本（层级 Reservation 的载体）。

    只维护"还剩多少可分配"以及"已创建的子 Reservation"，不维护
    独立余额（余额最终由 Harness 的 `BudgetLedger` 结算）。
    """

    # Root Run 的总预算上限
    root_total: int
    # 为"最终汇总"预留的预算（§14.12 要求 Coordinator 必须预留），
    # 防止子任务把预算全部耗尽后，Coordinator 连生成最终汇总报告的 Token 都没有
    synthesis_reserve: int = 0
    # 内部记录已创建的子任务预留表（task_id -> BudgetReservation）；前导下划线表示内部状态
    _reservations: dict[str, BudgetReservation] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """dataclass 初始化后自动执行：计算最初可分配给子任务的净剩余预算。"""
        # 一开始就先把汇总预留 `synthesis_reserve` 锁出，不参与子任务分配竞争
        self.remaining = self.root_total - self.synthesis_reserve

    def reserve(self, task_id: str, amount: int) -> BudgetReservation | None:
        """
        为子任务预留预算。

        返回 None 表示预留失败（剩余不足）。成功则减少剩余预算。
        """
        # 先检查再扣减：如果申请额大于当前可分配余额，直接拒绝并返回 None，杜绝超发（Over-commit）
        if amount > self.remaining:
            return None
        # 从父级可分配池中扣减对应额度
        self.remaining -= amount
        # 创建子任务专属的 Reservation 实例，初始 remaining 等于分配额 amount
        res = BudgetReservation(task_id=task_id, amount=amount, remaining=amount)
        # 登记到内部预留映射表中，便于汇总统计与追踪
        self._reservations[task_id] = res
        # 返回新创建的预留凭证
        return res

    def total_reserved(self) -> int:
        """统计所有子任务累计已预留的预算总额。"""
        return sum(r.amount for r in self._reservations.values())

    def available(self) -> int:
        """当前还可分配给新子任务的预算。"""
        return self.remaining

    def to_dict(self) -> dict[str, Any]:
        """导出预算分配快照字典，供日志监控、API 返回或前端进度展示。"""
        return {
            # Root Run 总预算
            "root_total": self.root_total,
            # 为最终汇总锁定的保底预留预算
            "synthesis_reserve": self.synthesis_reserve,
            # 当前仍可继续分配给新子任务的余额
            "available": self.available(),
            # 已经预留给各子任务的预算总和
            "total_reserved": self.total_reserved(),
        }
