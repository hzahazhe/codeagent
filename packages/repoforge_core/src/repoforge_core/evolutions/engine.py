from __future__ import annotations  # 开启延迟类型注解评估

from collections.abc import Callable  # 导入可调用对象（函数/回调）的类型注解
from dataclasses import dataclass, field  # 导入数据类工具
from enum import StrEnum  # 导入字符串枚举基类
from typing import Any  # 导入任意类型注解

from repoforge_core.evolutions.candidates import (  # 从 candidates 模块导入候选状态、类型和核心数据类
    CandidateStatus,
    CandidateType,
    EvolutionCandidate,
)
from repoforge_core.evolutions.gates import (
    GateDecision,
    GateMetrics,
    PromotionGate,
    VersionPointer,
    check_safety_invariants,
    evaluate_promotion_gate,
    should_rollback,
)
from repoforge_core.evolutions.mining import (  # 从 mining 模块导入挖掘器和假设模型
    FailureMiner,
    ImprovementHypothesis,
)
from repoforge_core.evolutions.signals import EvolutionSignal  # 从 signals 模块导入进化信号模型


class EvolutionState(StrEnum):  # 定义进化引擎状态机枚举（与 CandidateStatus 保持严格映射）
    """进化候选的状态机（§34.12）。"""

    DISCOVERED = "discovered"  # 已发现
    PROPOSED = "proposed"  # 已提议
    EVALUATING = "evaluating"  # 评测中
    REJECTED = "rejected"  # 已拒绝
    WAITING_APPROVAL = "waiting_approval"  # 待人工审批
    CANARY = "canary"  # 灰度发布中
    PROMOTED = "promoted"  # 已全量推广
    ROLLED_BACK = "rolled_back"  # 已回滚
    RETIRED = "retired"  # 已退役


# 状态 → CandidateStatus 映射（保持两个枚举一致）
_STATE_TO_STATUS: dict[EvolutionState, CandidateStatus] = {  # 引擎状态到候选实体状态的显式映射表
    EvolutionState.DISCOVERED: CandidateStatus.DISCOVERED,
    EvolutionState.PROPOSED: CandidateStatus.PROPOSED,
    EvolutionState.EVALUATING: CandidateStatus.EVALUATING,
    EvolutionState.REJECTED: CandidateStatus.REJECTED,
    EvolutionState.WAITING_APPROVAL: CandidateStatus.WAITING_APPROVAL,
    EvolutionState.CANARY: CandidateStatus.CANARY,
    EvolutionState.PROMOTED: CandidateStatus.PROMOTED,
    EvolutionState.ROLLED_BACK: CandidateStatus.ROLLED_BACK,
    EvolutionState.RETIRED: CandidateStatus.RETIRED,
}


@dataclass
class EvolutionPipelineResult:
    """
    一次进化流水线的产物：失败模式 + 改进假设 + 候选列表 + 各候选门禁判定。
    """

    patterns: list[Any] = field(default_factory=list)
    hypotheses: list[ImprovementHypothesis] = field(default_factory=list)
    candidates: list[EvolutionCandidate] = field(default_factory=list)
    decisions: dict[str, GateDecision] = field(default_factory=dict)


class EvolutionEngine:  # 自我进化引擎核心编排类
    """
    自我进化引擎（闭环编排）。

    回调（全部可选注入，便于测试与解耦）：
    - `evaluate`：对候选跑离线评测，返回 GateMetrics
    - `require_approval`：需要人工审批时调用
    - `on_promote` / `on_rollback`：推广/回滚的副作用（写版本指针等）

    使用示例：
        engine = EvolutionEngine(miner=FailureMiner(min_samples=3))
        result = await engine.evolve(signals, hypotheses)
    """

    def __init__(  # 构造函数，支持注入自定义组件和副作用回调函数
        self,
        miner: FailureMiner | None = None,  # 可选的失败挖掘器实例
        gate: PromotionGate | None = None,  # 可选的发布门禁配置实例
        evaluate: Callable[[EvolutionCandidate], GateMetrics]
        | None = None,  # 离线评测回调：接收候选，返回评测指标
        require_approval: Callable[[EvolutionCandidate], bool]
        | None = None,  # 人工审批回调：接收候选，返回是否批准
        on_promote: Callable[[EvolutionCandidate], None]
        | None = None,  # 全量推广回调：执行更新线上配置等副作用
        on_rollback: Callable[[EvolutionCandidate], None]
        | None = None,  # 紧急回滚回调：执行恢复旧版本等副作用
    ) -> None:
        self.miner = miner or FailureMiner()  # 若未传入则使用默认配置的 FailureMiner
        self.gate = gate or PromotionGate()  # 若未传入则使用默认阈值的 PromotionGate
        self.evaluate = evaluate or (
            lambda c: GateMetrics()
        )  # 若未传入评测回调，默认返回全 0 指标的空对象
        self.require_approval = require_approval or (
            lambda c: True
        )  # 若未传入审批回调，默认自动返回 True（通过）
        self.on_promote = on_promote or (lambda c: None)  # 若未传入推广回调，默认执行空操作
        self.on_rollback = on_rollback or (lambda c: None)  # 若未传入回滚回调，默认执行空操作

    # ── 主流程 ──────────────────────────────────────────

    def mine_patterns(
        self, signals: list[EvolutionSignal]
    ) -> list[Any]:  # 流水线阶段 1：调用挖掘器聚合信号
        """阶段 1：失败模式挖掘（§34.5）。"""
        return self.miner.mine(signals)  # 委托给 FailureMiner 执行挖掘

    def build_candidates(
        self, hypotheses: list[ImprovementHypothesis]
    ) -> list[EvolutionCandidate]:  # 流水线阶段 2：将假设转化为具体候选补丁
        """
        阶段 2：根据假设生成候选。

        这里把假设映射为候选（MVP 用 rule-based 映射，真实系统可接入
        生成模型）。映射规则：
        - target_component 含 "retrieval" → retrieval_policy 候选
        - target_component 含 "prompt" → prompt 候选
        - 其余 → procedure_memory 候选
        """
        candidates: list[EvolutionCandidate] = []  # 初始化候选补丁列表
        for h in hypotheses:  # 遍历每一条改进假设
            component = h.target_component.lower()  # 将目标组件名称转为小写，便于关键字匹配
            if "retrieval" in component:  # 如果目标组件涉及检索（retrieval）
                cand = EvolutionCandidate(  # 构造检索策略类型的候选补丁
                    candidate_type=CandidateType.RETRIEVAL_POLICY,
                    base_version="retrieval-v2",  # 指定基线版本
                    candidate_version=f"retrieval-v3-{h.hypothesis_id}",  # 拼接生成新候选版本号
                    patch={"proposed_change": h.proposed_change},  # 将建议修改内容放入 patch
                    hypothesis_id=h.hypothesis_id,  # 绑定证据链 ID
                )
            elif "prompt" in component:  # 如果目标组件涉及提示词（prompt）
                cand = EvolutionCandidate(  # 构造提示词类型的候选补丁
                    candidate_type=CandidateType.PROMPT,
                    base_version="planner-v3",  # 指定基线版本
                    candidate_version=f"planner-v4-{h.hypothesis_id}",  # 拼接生成新候选版本号
                    patch={"proposed_change": h.proposed_change},  # 将建议修改内容放入 patch
                    hypothesis_id=h.hypothesis_id,  # 绑定证据链 ID
                )
            else:  # 其他组件统一归类为程序经验记忆（procedure_memory）
                cand = EvolutionCandidate(  # 构造程序经验记忆类型的候选补丁
                    candidate_type=CandidateType.PROCEDURE_MEMORY,
                    base_version="memory-v1",  # 指定基线版本
                    candidate_version=f"memory-v2-{h.hypothesis_id}",  # 拼接生成新候选版本号
                    patch={"content": h.proposed_change},  # 将建议修改内容放入 patch
                    hypothesis_id=h.hypothesis_id,  # 绑定证据链 ID
                )
            cand.status = (
                CandidateStatus.PROPOSED
            )  # 将候选状态从初始的 DISCOVERED 推进为 PROPOSED（已提议）
            candidates.append(cand)  # 加入结果列表
        return candidates  # 返回生成的全部候选补丁

    def evaluate_candidate(self, candidate: EvolutionCandidate) -> GateDecision:
        """
        阶段 3：不可变安全红线硬校验 + 离线评测 + 门禁判定（§34.8 / §34.9 / §34.13）。
        """
        candidate.status = CandidateStatus.EVALUATING  # 推进候选状态为评测中
        # 第一关：先过不可变安全红线——试图关闭沙箱/绕过审批/放开敏感文件的越权候选一票否决，绝不进入评测或审批
        violations = check_safety_invariants(candidate)
        if violations:  # 只要存在任何违规项，直接返回不通过决策并附带具体违规清单
            return GateDecision(passed=False, failures=violations)

        metrics = self.evaluate(candidate)  # 第二关：调用外部注入的真实离线评测回调（如 benchmark_repo 对比），产出客观指标
        return evaluate_promotion_gate(self.gate, metrics)  # 第三关：交由多维门禁阈值规则做出客观通过/拒绝裁决

    def run_full_pipeline(
        self,
        signals: list[EvolutionSignal],  # 从真实 Run 事件流抽取的进化信号集合
        hypotheses: list[ImprovementHypothesis] | None = None,  # 可选的外部手写假设（为 None 时自动从失败模式生成）
        require_approval: Callable[[EvolutionCandidate], bool] | None = None,  # 可选的本次运行专属人工审批回调
        *,
        total_runs: int | None = None,  # 可选的总运行次数（用于计算准确的失败率分母）
    ) -> EvolutionPipelineResult:
        """
        跑完整受控进化闭环：挖掘 → 自动假设（可覆盖）→ 候选 → 安全红线 → 离线门禁 → 人工审批 → 灰度。
        """
        patterns = self.miner.mine(signals, total_runs=total_runs)  # 阶段 1：聚类信号并挖掘显著失败模式
        # 阶段 2a：若调用方未显式传入假设，则自动由 FailureMiner 根据失败模式生成结构化改进假设
        effective_hypotheses = (
            list(hypotheses) if hypotheses is not None else self.miner.propose_hypotheses(patterns)
        )
        candidates = self.build_candidates(effective_hypotheses)  # 阶段 2b：将每条改进假设编译为带版本号的进化候选补丁
        decisions: dict[str, GateDecision] = {}  # 记录每个候选版本对应的最终门禁判定结果

        for cand in candidates:  # 逐个候选走完整的安全门禁与审批状态机
            decision = self.evaluate_candidate(cand)  # 执行“安全红线 + 离线评测 + 量化门禁”三连检
            decisions[cand.candidate_version] = decision  # 存档该候选的门禁决策
            if not decision.passed:  # 门禁未通过 -> 状态直接置为 REJECTED，阻止进入线上
                cand.status = CandidateStatus.REJECTED
                continue

            if self.gate.require_human_approval:  # 若门禁开启人工把关（生产环境默认开启）
                cand.status = CandidateStatus.WAITING_APPROVAL  # 先切到待审批状态，留痕可观测
                # 优先使用本次调用传入的审批回调，否则回退到引擎初始化时注册的回调
                approved = (
                    require_approval(cand)
                    if require_approval is not None
                    else self.require_approval(cand)
                )
                if not approved:  # 人工审批驳回 -> 置为 REJECTED 并覆写决策原因
                    cand.status = CandidateStatus.REJECTED
                    decisions[cand.candidate_version] = GateDecision(
                        passed=False, failures=["人工审批未通过"]
                    )
                    continue

            cand.status = CandidateStatus.CANARY  # 全部关卡通过 -> 进入灰度发布状态（待 monitor_canary 监控后全量或回滚）

        return EvolutionPipelineResult(  # 打包返回本次闭环全链路产物，便于前端展示、审计与自动化验证
            patterns=patterns,
            hypotheses=effective_hypotheses,
            candidates=candidates,
            decisions=decisions,
        )

    # ── 灰度监控与推广/回滚 ────────────────────────────

    def monitor_canary(  # 灰度期间的在线监控与决策方法
        self,
        candidate: EvolutionCandidate,  # 正在灰度的候选补丁
        metrics: dict[str, Any],  # 实时采集的在线监控指标字典
        rollback_thresholds: dict[str, float],  # 回滚熔断阈值配置
    ) -> CandidateStatus:  # 返回候选补丁的最终决策状态
        """
        灰度期间监控指标（§34.10 / §34.11）。

        指标退化 → 回滚（触发 on_rollback）；否则 → 推广（触发 on_promote）。
        """
        if should_rollback(
            metrics, rollback_thresholds
        ):  # 调用 gates.py 的熔断逻辑检查指标是否恶化
            candidate.status = CandidateStatus.ROLLED_BACK  # 若触发回滚条件，状态改为 ROLLED_BACK
            self.on_rollback(candidate)  # 触发外部注入的回滚副作用回调（如切换版本指针、发送告警）
        else:  # 若灰度期间所有指标均健康正常
            candidate.status = CandidateStatus.PROMOTED  # 状态改为 PROMOTED（全量推广）
            self.on_promote(candidate)  # 触发外部注入的推广副作用回调（如将流量切至 100%）
        return candidate.status  # 返回更新后的状态

    # ── 版本指针管理（回滚语义，§34.11）─────────────────

    @staticmethod  # 静态方法，作为工具函数挂载在引擎类上
    def rollback_version(
        pointer: VersionPointer, to: str
    ) -> VersionPointer:  # 版本指针回滚快捷方法
        """切换版本指针回滚（不改历史）。"""
        return pointer.rollback(to)
