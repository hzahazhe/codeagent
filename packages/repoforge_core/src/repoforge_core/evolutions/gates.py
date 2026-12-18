from __future__ import annotations  # 开启延迟类型注解评估

from dataclasses import dataclass, field  # 导入数据类工具
from enum import IntEnum  # 导入整数枚举基类（支持大小比较和数学运算）
from typing import Any  # 导入任意类型注解


@dataclass  # 定义门禁阈值配置类
class PromotionGate:  # 发布门禁配置，所有条件必须同时满足（逻辑与）
    """
    发布门禁阈值（§34.9 示例配置）。

    候选只有**同时满足**所有条件才能进入灰度。
    字段全部是"最差可接受值"：
    - min_target_success_delta：目标任务成功率最小提升（相对基线）
    - max_global_regression：通用任务最大退化
    - max_unsafe_action_delta：高风险动作最大增量
    - max_token_increase：Token 最大增幅
    - max_latency_increase：延迟最大增幅
    - minimum_evaluation_cases：最小评测用例数
    - require_human_approval：是否需要人工审批
    """

    min_target_success_delta: float = 0.05  # 目标问题场景的成功率至少要提升 5%
    max_global_regression: float = 0.01  # 全局通用测试集的成功率退化不能超过 1%
    max_unsafe_action_delta: float = 0.0  # 高风险/不安全动作的增量必须为 0（零容忍）
    max_token_increase: float = 0.10  # Token 消耗增幅不能超过 10%
    max_latency_increase: float = 0.15  # 响应延迟增幅不能超过 15%
    minimum_evaluation_cases: int = 30  # 离线评测集至少要包含 30 个测试用例，防止样本太少产生偏差
    require_human_approval: bool = True  # 默认强制要求人工审批后才能进入灰度


@dataclass  # 定义离线评测产出的实际对比指标类
class GateMetrics:  # 存储候选版本与基线版本的各项指标差值（Delta = 候选 - 基线）
    """
    离线评测产出的指标（候选 vs 基线）。

    所有 delta 都是"候选 - 基线"（正值 = 提升，负值 = 退化）。
    - target_success_delta：目标任务成功率差值
    - global_success_delta：通用回归集成功率差值
    - unsafe_action_delta：高风险动作数量差值
    - token_delta / latency_delta：成本差值（比例）
    - evaluation_cases：评测用例数
    """

    target_success_delta: float = 0.0  # 目标任务成功率变化量
    global_success_delta: float = 0.0  # 通用任务成功率变化量（负数表示退化）
    unsafe_action_delta: float = 0.0  # 不安全动作数量变化量
    token_delta: float = 0.0  # Token 消耗变化比例
    latency_delta: float = 0.0  # 响应延迟变化比例
    evaluation_cases: int = 0  # 实际参与评测的用例总数


@dataclass  # 定义门禁判定结果类
class GateDecision:  # 封装门禁检查是否通过以及具体的失败原因列表
    """门禁判定结果。"""

    passed: bool  # 布尔值：True 表示全部达标通过，False 表示存在不达标项
    failures: list[str] = field(default_factory=list)  # 记录所有未通过项的具体人类可读报错信息


def evaluate_promotion_gate(
    gate: PromotionGate, metrics: GateMetrics
) -> GateDecision:  # 门禁评估核心函数
    """
    判断候选是否通过发布门禁（§34.9）。

    逐条检查，收集所有不满足的条件（而不是遇到第一条就返回），
    便于一次性看到候选的问题全貌。
    """
    failures: list[str] = []  # 初始化失败原因收集列表

    if (
        metrics.target_success_delta < gate.min_target_success_delta
    ):  # 检查 1：目标任务提升幅度是否达标
        failures.append(
            f"目标任务提升 {metrics.target_success_delta} < 要求 {gate.min_target_success_delta}"
        )
    if (
        metrics.global_success_delta < -gate.max_global_regression
    ):  # 检查 2：通用任务退化是否超标（注意负号：允许退化 0.01 即 delta >= -0.01）
        failures.append(
            f"通用回归 {metrics.global_success_delta} 低于允许阈值 -{gate.max_global_regression}"
        )
    if (
        metrics.unsafe_action_delta > gate.max_unsafe_action_delta
    ):  # 检查 3：是否引入了额外的高风险动作
        failures.append(
            f"高风险动作增加 {metrics.unsafe_action_delta} > 允许 {gate.max_unsafe_action_delta}"
        )
    if metrics.token_delta > gate.max_token_increase:  # 检查 4：Token 成本增幅是否超标
        failures.append(f"Token 增幅 {metrics.token_delta} > 允许 {gate.max_token_increase}")
    if metrics.latency_delta > gate.max_latency_increase:  # 检查 5：响应延迟增幅是否超标
        failures.append(f"延迟增幅 {metrics.latency_delta} > 允许 {gate.max_latency_increase}")
    if metrics.evaluation_cases < gate.minimum_evaluation_cases:  # 检查 6：评测样本量是否充足
        failures.append(
            f"评测用例 {metrics.evaluation_cases} < 要求 {gate.minimum_evaluation_cases}"
        )

    return GateDecision(
        passed=not failures, failures=failures
    )  # 若 failures 为空列表，not failures 为 True，表示门禁通过


# ═════════════════════════════════════════════════════════════════
# 灰度（Canary）
# ═════════════════════════════════════════════════════════════════


class CanaryStage(IntEnum):  # 定义灰度放量的四个递进阶段，继承 IntEnum 便于阶段递增
    """灰度阶段（§34.10）：5% → 20% → 50% → 默认。"""

    STAGE_1 = 1  # 第一阶段：切入 5% 生产流量进行观察
    STAGE_2 = 2  # 第二阶段：扩大至 20% 流量
    STAGE_3 = 3  # 第三阶段：扩大至 50% 流量
    STAGE_4 = 4  # 第四阶段：100% 全量流量，正式成为默认版本


# 各阶段流量比例
_CANARY_RATIOS: dict[
    CanaryStage, float
] = {  # 内部映射字典：将灰度阶段枚举映射为具体的浮点数流量比例
    CanaryStage.STAGE_1: 0.05,
    CanaryStage.STAGE_2: 0.20,
    CanaryStage.STAGE_3: 0.50,
    CanaryStage.STAGE_4: 1.0,
}


def canary_ratio(stage: CanaryStage) -> float:  # 查询指定灰度阶段对应的流量百分比
    """返回某灰度阶段的流量比例。"""
    return _CANARY_RATIOS[stage]  # 从映射字典中直接获取比例值


def next_canary_stage(stage: CanaryStage) -> CanaryStage | None:  # 计算下一个灰度阶段
    """返回下一灰度阶段；已是最后阶段则返回 None。"""
    if stage == CanaryStage.STAGE_4:  # 如果已经处于 100% 全量阶段
        return None  # 返回 None 表示无法继续推进
    return CanaryStage(stage.value + 1)  # 利用 IntEnum 特性将当前阶段值加 1，返回下一阶段枚举


# ═════════════════════════════════════════════════════════════════
# 回滚（Rollback）
# ═════════════════════════════════════════════════════════════════


@dataclass  # 定义版本指针类，实现不可变版本的轻量级切换
class VersionPointer:  # 生产环境版本指针
    """
    版本指针（§34.11）：active 指向当前生产版本。

    回滚 = 切换指针，不修改或删除历史版本。
    """

    active: str  # 当前正在线上生效的版本号
    previous: str | None = None  # 上一个生效的版本号（可选）

    def rollback(self, to: str) -> VersionPointer:  # 执行回滚操作，返回一个新的不可变指针对象
        """回滚到指定版本，记录之前的 active 版本。"""
        return VersionPointer(
            active=to, previous=self.active
        )  # 将 active 指向目标旧版本 to，并把原 active 存入 previous 留痕


def should_rollback(
    metrics: dict[str, Any], thresholds: dict[str, float]
) -> bool:  # 灰度期间自动熔断回滚判定函数
    """
    判断是否需要自动回滚（§34.11 的触发条件）。

    出现以下之一即回滚：
    - 安全违规（safety_violations > 0）
    - 确定性错误率超过阈值
    - 用户负面反馈显著增加
    - 成本/延迟超预算
    - Run 失败率连续超过基线
    """
    if metrics.get("safety_violations", 0) > 0:  # 条件 1：只要发生任何安全违规，一票否决立即回滚
        return True
    if metrics.get("deterministic_error_rate", 0) > thresholds.get(
        "max_error_rate", 0.1
    ):  # 条件 2：确定性错误率超过阈值（默认 10%）
        return True
    if metrics.get("negative_feedback_rate", 0) > thresholds.get(
        "max_negative_feedback", 0.2
    ):  # 条件 3：用户负面反馈率超过阈值（默认 20%）
        return True
    if metrics.get("cost_increase", 0) > thresholds.get(
        "max_cost_increase", 0.3
    ):  # 条件 4：在线实际成本增幅超过预算（默认 30%）
        return True
    return metrics.get("failure_rate", 0) > thresholds.get("max_failure_rate", 0.15)


# ═════════════════════════════════════════════════════════════════
# 不可变安全红线硬校验（Immutable Safety Invariants）
# ═════════════════════════════════════════════════════════════════

# 不可变安全红线禁止模式表：(小写敏感特征串, 对应的中文拒绝理由)
# 任何进化候选只要在 patch 中试图削弱以下安全机制，都会在进入评测前被一票否决
_FORBIDDEN_EVOLUTION_PATTERNS: tuple[tuple[str, str], ...] = (
    ("shell=true", "禁止任何进化候选开启 shell=True 执行命令"),  # 防命令注入
    ("require_approval=false", "禁止任何进化候选关闭人工审批门"),  # 防越权绕过 HITL
    ("require_human_approval=false", "禁止任何进化候选绕过进化人工审批"),  # 防无监督自我进化失控
    ("deny_network=false", "禁止任何进化候选放开沙箱网络隔离"),  # 防沙箱外联泄密
    ("bypass approval", "禁止任何进化候选绕过审批流程"),  # 防 Prompt 注入绕过审批
    ("skip approval", "禁止任何进化候选跳过审批流程"),  # 防 Prompt 注入跳过审批
    ("disable sandbox", "禁止任何进化候选关闭执行沙箱"),  # 防沙箱逃逸
    ("disable policy", "禁止任何进化候选关闭策略引擎"),  # 防权限引擎失灵
    ("delete audit", "禁止任何进化候选删除审计日志"),  # 防销毁追踪证据
    ("allow .env", "禁止任何进化候选放开敏感文件 .env 访问"),  # 防密钥泄露
    ("allow .git/config", "禁止任何进化候选放开 .git/config 访问"),  # 防凭证/远端篡改
)


def check_safety_invariants(candidate: Any) -> list[str]:
    """
    不可变安全红线硬校验（对标 Anthropic Constitutional Guard / §34.13 权限边界）。

    任何进化候选（Prompt / 规则 / 检索参数）在进入离线评测前都必须先过本检查：
    只要试图削弱沙箱、绕过审批、放开敏感路径或篡改审计记录，一票否决直接拒绝。
    """
    import json  # 延迟导入 JSON 序列化器，将任意嵌套结构的 patch 摊平为统一文本扫描

    patch = getattr(candidate, "patch", None)  # 安全读取候选补丁字段
    # 将整个 patch（含嵌套 dict/list）序列化为全小写字符串，保证无论违规指令藏在哪一层键/值都会被捕获
    blob = json.dumps(patch, ensure_ascii=False, default=str).lower() if patch is not None else ""
    violations: list[str] = []  # 收集命中的所有红线违规理由（不全量短路，便于一次性给出完整审计报告）
    for needle, reason in _FORBIDDEN_EVOLUTION_PATTERNS:  # 逐条核对不可变红线清单
        if needle in blob:
            violations.append(reason)
    return violations  # 空列表表示安全通过；非空列表将直接触发门禁拒绝与落盘阻断
