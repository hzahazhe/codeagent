"""
预算账本（Budget Ledger）────────────────────────────────────────

每个 Run 有多个维度的预算限制:
- Token 数: 防止模型调用过于昂贵
- 工具调用次数: 防止无限循环调用工具
- 执行时间: 防止任务卡死
- 费用: 防止单次任务花费过多

预算账本的作用:
1. 实时追踪各类资源的使用量
2. 每次操作前检查是否超预算
3. 超预算时自动终止执行

预算耗尽不能自动恢复——用户必须创建新的 Run 并调整预算。

【校招/面试学习要点】
1. 为什么要做多维度预算控制？
   Agent 具有自主循环能力（Loop），单一指标无法兜底所有失控场景：
   - 免费本地工具死循环不会烧 Token/费用，但会耗尽 `tool_calls` 和 `wall_time`；
   - 长上下文高单价模型调用几次就可能烧穿 `cost_usd` 或 `tokens`。
2. 为什么计时使用 `time.monotonic()` 而不是 `time.time()`？
   系统时钟（wall clock）可能被 NTP 对时或人工修改而向前/向后跳变，
   单调时钟只增不减，专用于精确测量时间间隔（duration）。
3. 为什么引入 `WARNING`（80% 阈值）中间状态？
   提前预警可让上层 Harness 触发告警事件、提醒前端，或引导 Agent 尽快收尾总结，
   避免突然硬中断导致前功尽弃。
"""

# 启用延迟类型注解求值（PEP 563）：把函数/类中的类型注解作为字符串延后解析，
# 支持前向引用（Forward Reference）及更流畅的联合类型写法，且降低运行期导入开销。
from __future__ import annotations

# dataclass 用于以声明式语法自动生成 __init__ / __repr__ / __eq__，减少样板代码。
from dataclasses import dataclass
# StrEnum（Python 3.11+）同时继承 str 和 Enum，枚举值本身就是字符串，
# 可直接用于 JSON 序列化、日志输出和字符串比对，无需额外 .value 转换。
from enum import StrEnum
# UUID 用于唯一标识每一次 Run，避免自增整型 ID 在分布式场景下冲突或泄露业务量。
from uuid import UUID


class BudgetStatus(StrEnum):
    """预算检查结果枚举：采用三态设计（正常 / 预警 / 超限）。"""

    OK = "ok"  # 预算充足（所有受限维度均未达到 80% 预警线）
    WARNING = "warning"  # 接近上限（至少一个维度超过 80%，但尚未超过 100%）
    EXCEEDED = "exceeded"  # 已超预算（至少一个维度严格超过上限，必须停止继续执行）


@dataclass
class BudgetLimits:
    """
    预算上限配置。

    所有字段都可以为 None（不限制该维度）。
    注意区分 `None`（不设限）与 `0`（上限为 0，任何消耗都会超限），
    因此下方校验必须显式使用 `is not None`，而不能写 `if self.limits.max_xxx:`。

    示例:
        BudgetLimits(
            max_model_tokens=120000,
            max_tool_calls=80,
            max_wall_time_seconds=1800,
            max_cost_usd=5.0,
        )
    """

    # 允许消耗的最大模型 Token 总数（输入 + 输出），None 表示不限制
    max_model_tokens: int | None = None
    # 允许执行的最大工具调用总次数，用于遏制 Agent 陷入工具调用死循环，None 表示不限制
    max_tool_calls: int | None = None
    # 允许运行的最大墙上时间（秒），防止慢工具或长等待导致任务永久挂起，None 表示不限制
    max_wall_time_seconds: int | None = None
    # 允许花费的最大费用（美元），直接从成本维度做兜底风控，None 表示不限制
    max_cost_usd: float | None = None


@dataclass
class BudgetLedger:
    """
    预算账本——追踪 Run 的资源消耗。

    设计思想：采用“账本（Ledger）”抽象，将“上限配置（BudgetLimits）”与
    “实时消耗状态（tokens_used / tool_calls_made / cost_usd）”聚合在单次 Run 维度内，
    每次模型调用或工具执行后累加记账，并在下一步开始前通过 `can_continue()` 做熔断判断。

    用法:
        ledger = BudgetLedger(run_id, limits)
        ledger.record_token_usage(5000)  # 消耗 5000 token
        status = ledger.check()  # BudgetStatus.OK
        if ledger.can_continue():  # True
            ...
    """

    # 本账本归属的 Run 唯一 ID，用于日志追踪与持久化关联
    run_id: UUID
    # 该次 Run 对应的多维预算上限配置
    limits: BudgetLimits

    # ── 已消耗量（运行时可变累加状态）──────────────────────────────
    # 累计已消耗的模型 Token 数量，初始为 0
    tokens_used: int = 0
    # 累计已发起的工具调用次数，初始为 0
    tool_calls_made: int = 0
    # 累计已产生的估算费用（美元），初始为 0.0
    cost_usd: float = 0.0
    # Run 启动时的 time.monotonic() 单调时间戳；None 表示尚未启动计时
    started_at: float | None = None  # time.monotonic() 时间戳

    def record_token_usage(self, tokens: int) -> None:
        """记录 token 消耗。"""
        # 将本次模型响应消耗的 Token 数累加到总账中
        self.tokens_used += tokens

    def record_tool_call(self) -> None:
        """记录一次工具调用。"""
        # 每调用一次工具计数器加 1
        self.tool_calls_made += 1

    def record_cost(self, usd: float) -> None:
        """记录费用消耗。"""
        # 将本次调用产生的美元费用累加到总费用中
        self.cost_usd += usd

    def check(self) -> BudgetStatus:
        """
        检查当前预算状态。

        返回 OK/WARNING/EXCEEDED。
        WARNING 表示已消耗 80% 但尚未超限。

        设计要点：
        - 遵循“最严格优先”原则（木桶效应）：只要任一维度超限，整体状态即为 EXCEEDED；
          否则只要任一维度触发 80% 预警线，整体状态为 WARNING；全未触发才是 OK。
        - 使用 `overs` 和 `warnings` 列表分别收集触发维度，既清晰又方便后续扩展日志/明细。
        """
        # 记录已超过 100% 上限的维度名称
        overs: list[str] = []
        # 记录已超过 80% 预警线但未超 100% 的维度名称
        warnings: list[str] = []

        # ── 1. Token 预算检查 ──────────────────────────────────────
        # 显式判断 is not None，防止 max_model_tokens=0 时被误判为“不限制”
        if self.limits.max_model_tokens is not None:
            # 严格大于上限时标记为超限
            if self.tokens_used > self.limits.max_model_tokens:
                overs.append("tokens")
            # 未超限但超过上限的 80% 时标记为预警
            elif self.tokens_used > self.limits.max_model_tokens * 0.8:
                warnings.append("tokens")

        # ── 2. 工具调用次数预算检查 ────────────────────────────────
        # 仅当配置了工具调用上限时才进行校验
        if self.limits.max_tool_calls is not None:
            # 超过最大调用次数则记入超限列表
            if self.tool_calls_made > self.limits.max_tool_calls:
                overs.append("tool_calls")
            # 超过 80% 阈值则记入预警列表
            elif self.tool_calls_made > self.limits.max_tool_calls * 0.8:
                warnings.append("tool_calls")

        # ── 3. 费用预算检查 ────────────────────────────────────────
        # 仅当配置了美元费用上限时才进行校验
        if self.limits.max_cost_usd is not None:
            # 超过费用上限则记入超限列表
            if self.cost_usd > self.limits.max_cost_usd:
                overs.append("cost")
            # 超过 80% 费用阈值则记入预警列表
            elif self.cost_usd > self.limits.max_cost_usd * 0.8:
                warnings.append("cost")

        # 优先级 1：任一维度超限 → 立即返回 EXCEEDED（熔断）
        if overs:
            return BudgetStatus.EXCEEDED
        # 优先级 2：无超限但有维度进入预警区 → 返回 WARNING
        if warnings:
            return BudgetStatus.WARNING
        # 优先级 3：所有受限维度均在安全水位内 → 返回 OK
        return BudgetStatus.OK

    def can_continue(self) -> bool:
        """是否还可以继续执行。"""
        # OK 和 WARNING 都允许继续执行，只有 EXCEEDED 会阻断后续步骤
        return self.check() != BudgetStatus.EXCEEDED

    def get_wall_time_seconds(self) -> float | None:
        """
        获取已消耗的墙上时间（秒）。

        仅当设置了最大时间且已记录开始时间时可用。
        """
        # 若尚未记录启动时间戳，则无法计算耗时，直接返回 None
        if self.started_at is None:
            return None
        # 函数内延迟导入 time 模块，按需加载
        import time

        # 用当前单调时钟减去起始单调时钟，得到不受系统时间回拨影响的真实耗时（秒）
        return time.monotonic() - self.started_at

    def to_dict(self) -> dict:
        """导出为 JSON 兼容字典（存入 Run.usage）。"""
        return {
            # 累计消耗的 Token 总数
            "tokens_used": self.tokens_used,
            # 累计执行的工具调用次数
            "tool_calls_made": self.tool_calls_made,
            # 保留 4 位小数，避免二进制浮点数累加产生的尾数噪音（如 0.00030000000000000003）
            "cost_usd": round(self.cost_usd, 4),
            # 若未计时（None）则兜底为 0，并保留 1 位小数方便前端展示与落库
            "wall_time_seconds": round(self.get_wall_time_seconds() or 0, 1),
        }
