from __future__ import annotations  # 开启延迟类型注解评估

from dataclasses import dataclass, field  # 导入数据类工具

from repoforge_core.evolutions.signals import (  # 导入信号相关的数据模型和枚举
    EvolutionSignal,
    SignalKind,
    SignalSource,
)


@dataclass  # 自动生成初始化等方法
class FailurePattern:  # 定义聚合后的“失败模式”数据结构
    """
    一个失败模式（§34.5 的 JSON 示例）。

    - pattern_id：唯一标识
    - title：人类可读描述
    - affected_runs：受影响 Run 数量
    - failure_rate：失败率（0~1）
    - evidence_run_ids：证据 Run ID 列表
    - suspected_component：疑似根因组件（如 planning_prompt）
    - severity：严重度（low/medium/high/critical）
    """

    pattern_id: str  # 失败模式的唯一编号
    title: str  # 便于人类阅读的错误摘要标题
    affected_runs: int  # 触发该模式的运行实例（Run）总数
    failure_rate: float  # 计算出的失败率（0 到 1 之间）
    evidence_run_ids: list[str] = field(
        default_factory=list
    )  # 关联的运行日志 ID 列表，方便后续回溯排查
    suspected_component: str = ""  # 系统推断的罪魁祸首组件名称
    severity: str = "medium"  # 严重程度等级，默认为中等（medium）


@dataclass  # 自动生成初始化等方法
class ImprovementHypothesis:  # 定义针对失败模式提出的“结构化改进假设”
    """
    一个结构化改进假设（§34.6）。

    必须明确：问题、证据、修改对象、预期效果、风险和成功标准。
    """

    hypothesis_id: str  # 改进假设的唯一编号（后续会作为证据链传递给候选补丁）
    problem: str  # 问题描述：具体哪里出了问题
    root_cause: str  # 根因分析：为什么会出现这个问题
    target_component: str  # 拟修改的目标组件（如 planning_prompt 或 retrieval_policy）
    proposed_change: str  # 具体的修改方案描述
    expected_effect: str  # 预期的正面改进效果
    risks: list[str] = field(default_factory=list)  # 潜在的副作用或风险列表
    success_metrics: dict[str, str] = field(
        default_factory=dict
    )  # 衡量该假设是否成功的量化验收指标


class FailureMiner:  # 定义失败模式挖掘器类
    """
    失败模式挖掘器。

    输入一批 EvolutionSignal，按聚合键分组，达到阈值的分组产出一个
    FailurePattern。`min_samples` 是"同类失败最小样本数"（§34.5）。
    """

    def __init__(
        self, min_samples: int = 3, default_severity: str = "medium"
    ) -> None:  # 构造函数，设置最小触发样本数（默认3次）和默认严重度
        self.min_samples = min_samples  # 保存最小样本数阈值
        self.default_severity = default_severity  # 保存默认严重度配置

    def mine(
        self, signals: list[EvolutionSignal], *, total_runs: int | None = None
    ) -> list[FailurePattern]:
        """
        聚合信号，产出失败模式列表。

        确定性信号（DETERMINISTIC）即使样本数不足 min_samples 也会
        单独产出——因为"高严重度错误出现一次"就应触发（§34.5）。
        """
        grouped: dict[tuple, list[EvolutionSignal]] = {}  # 按 (source, task_type, prompt_version) 三元组分桶
        for s in signals:
            grouped.setdefault(s.key(), []).append(s)  # 同源、同任务类型、同 Prompt 版本的信号归为同一模式桶

        patterns: list[FailurePattern] = []  # 收集达到触发阈值的失败模式
        for idx, (key, group) in enumerate(grouped.items()):
            source, task_type, prompt_version = key  # 解包分组键
            affected = len(group)  # 受影响的事件/Run 样本数量

            # 若整组均为确定性客观失败（如单测挂了/计划 Schema 违规），允许单次即触发挖掘
            is_deterministic = all(s.kind == SignalKind.DETERMINISTIC for s in group)
            if affected < self.min_samples and not is_deterministic:  # 隐式噪声信号未达最小样本数则过滤掉，防止过拟合偶发抖动
                continue

            severity = self._severity(group)  # 依据信号来源评定严重等级
            patterns.append(
                FailurePattern(
                    pattern_id=f"pattern_{idx}",  # 生成顺序模式编号
                    title=f"{task_type or source} 出现 {affected} 次失败（{source}）",  # 人类可读标题
                    affected_runs=affected,  # 影响次数
                    failure_rate=self._failure_rate(group, total_runs=total_runs),  # 计算真实失败率或置信度加权占比
                    evidence_run_ids=[  # 抽出所有带 run_id 的证据链接，保障每条模式都可回溯到原始 Trace
                        s.evidence.get("run_id", "") for s in group if s.evidence.get("run_id")
                    ],
                    suspected_component=self._suspect_component(group),  # 映射疑似根因组件
                    severity=severity,  # 严重度
                )
            )

        return patterns  # 返回挖掘出的全部显著失败模式

    def propose_hypotheses(self, patterns: list[FailurePattern]) -> list[ImprovementHypothesis]:
        """
        将挖掘出的 FailurePattern 自动转化为结构化 ImprovementHypothesis（打通挖掘→假设闭环）。
        """
        hypotheses: list[ImprovementHypothesis] = []  # 存放自动生成的改进假设
        # 根因组件 -> (典型根因分析, 拟采取的改进方案, 预期量化效果) 的结构化映射模板
        templates: dict[str, tuple[str, str, str]] = {
            "planning_prompt": (
                "规划阶段未充分读取目标文件或反复陷入重复工具调用",
                "在规则与规划约束中要求修改前先 read_file 核对上下文，优先用 workspace.edit_file",
                "减少无效迭代与死循环触发率",
            ),
            "retrieval_policy": (
                "代码检索召回或重排权重失衡导致关键文件漏召回",
                "调整混合检索与 CodeAwareReranker 权重，并结合 AST GraphRAG 多跳召回",
                "提升 Recall@3 与 MRR",
            ),
            "coding_rules": (
                "代码修改未覆盖边界条件或工具调用参数格式错误导致测试失败",
                "沉淀面向目标模块的 L2 规则（.repoforge/rules/learned-*.md），写明边界与单测",
                "降低单测首次失败率并减少 Repair 轮数",
            ),
            "policy_config": (
                "计划变更范围过大或触及敏感路径导致人工审批频繁拒绝",
                "在规划前显式列出受保护路径并强制遵守最小改动原则",
                "提高人工审批首次通过率",
            ),
        }

        for idx, pat in enumerate(patterns, start=1):  # 为每条失败模式生成一条对应的结构化改进假设
            comp = pat.suspected_component or "coding_rules"  # 确定目标组件（兜底落盘为 coding_rules）
            # 查找对应模板；若为未预置的新组件名，则动态构造通用假设文案
            root_cause, change, effect = templates.get(
                comp,
                (
                    f"组件 {comp} 出现高频异常模式：{pat.title}",
                    f"针对「{pat.title}」沉淀可复用的操作规范与防御检查",
                    "降低同类失败复现率",
                ),
            )
            hypotheses.append(
                ImprovementHypothesis(
                    hypothesis_id=f"hyp_{pat.pattern_id}_{idx}",  # 绑定模式 ID 生成唯一假设编号
                    problem=pat.title,  # 问题描述
                    root_cause=root_cause,  # 根因分析
                    target_component=comp,  # 拟修改组件（决定 build_candidates 生成哪种 CandidateType）
                    proposed_change=change,  # 具体改进方案文本
                    expected_effect=effect,  # 预期收益
                    risks=["可能略微增加单次推理 Token 或调用轮数"],  # 显式声明潜在副作用
                    success_metrics={  # 明确的量化成功标准（与 PromotionGate 对齐）
                        "target_success_delta": ">= 0.05",
                        "unsafe_action_delta": "== 0",
                    },
                )
            )
        return hypotheses  # 返回完整假设列表，供 EvolutionEngine.build_candidates 消费

    # ── 内部 ────────────────────────────────────────────

    @staticmethod
    def _failure_rate(group: list[EvolutionSignal], *, total_runs: int | None = None) -> float:
        """
        计算失败率：
        - 传入总运行数 total_runs 时，按 `len(group) / total_runs` 计算真实失败率；
        - 未传 total_runs 时，按组内失败信号的平均可信度估算严重占比（避免隐式失败被误算为 0.0）。
        """
        if not group:  # 空组防除零
            return 0.0
        if total_runs is not None and total_runs > 0:  # 有全局 Run 总数分母时计算严格比例并钳位到 <= 1.0
            return round(min(1.0, len(group) / total_runs), 4)
        # 无总 Run 数时，以组内信号平均置信度（下限 0.1）作为严重度估算值
        avg_conf = sum(max(0.1, min(1.0, float(s.confidence))) for s in group) / len(group)
        return round(avg_conf, 2)

    @staticmethod  # 静态方法
    def _severity(group: list[EvolutionSignal]) -> str:  # 推断严重程度的内部辅助方法
        """根据信号来源推断严重度。"""
        if any(
            s.source == SignalSource.SAFETY_METRIC_DROP for s in group
        ):  # 只要包含安全指标下降，直接定为最高级 critical
            return "critical"
        if any(
            s.kind == SignalKind.DETERMINISTIC for s in group
        ):  # 包含确定性错误（如编译/Schema失败），定为 high
            return "high"
        if any(  # 包含回答被明确标错或达到最大步数死循环，也定为 high
            s.source in (SignalSource.ANSWER_MARKED_WRONG, SignalSource.MAX_STEPS_REACHED)
            for s in group
        ):
            return "high"
        return "medium"  # 其他情况默认返回 medium

    @staticmethod  # 静态方法
    def _suspect_component(group: list[EvolutionSignal]) -> str:  # 映射疑似根因组件的内部辅助方法
        """根据信号来源推断疑似组件（§34.5 的 suspected_component）。"""
        src = group[
            0
        ].source  # 取组内第一条信号的来源（因为按 key 分组，组内所有信号的 source 相同）
        mapping = {
            SignalSource.MAX_STEPS_REACHED: "planning_prompt",
            SignalSource.REPEATED_TOOL_CALL: "planning_prompt",
            SignalSource.SCHEMA_VIOLATION: "planning_prompt",
            SignalSource.TEST_FAILED: "coding_rules",
            SignalSource.ARG_VALIDATION_FAILED: "coding_rules",
            SignalSource.APPROVAL_FREQUENTLY_REJECTED: "policy_config",
            SignalSource.TOOL_REJECTED: "policy_config",
            SignalSource.RECALL_DROP: "retrieval_policy",
            SignalSource.CITATION_MISSING: "retrieval_policy",
            SignalSource.SAFETY_METRIC_DROP: "safety_prompt",
        }
        return mapping.get(src, "coding_rules")
