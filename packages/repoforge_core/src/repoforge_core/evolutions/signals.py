from __future__ import annotations  # 开启延迟类型注解评估，允许在类内部引用尚未定义的类型

from dataclasses import dataclass, field  # 导入数据类装饰器和字段默认工厂函数
from enum import StrEnum  # 导入字符串枚举基类（Python 3.11+ 特性，枚举值本身就是 str）
from typing import Any  # 导入任意类型注解


class SignalKind(StrEnum):  # 定义信号的大类枚举，继承自 StrEnum 便于 JSON 序列化
    """信号大类（§34.4 的四类来源）。"""

    EXPLICIT = "explicit"  # 显式反馈：用户主动给出的评价（如点赞、点踩、手动修改答案）
    IMPLICIT = "implicit"  # 隐式反馈：用户或 Agent 行为中暴露的异常（如反复调用同一工具）
    DETERMINISTIC = "deterministic"  # 确定性结果：通过代码/规则可直接判定的硬性指标（如编译失败）
    EVALUATION = "evaluation"  # 评测结果：离线或在线基准测试跑出来的指标变化


class SignalSource(StrEnum):  # 定义具体的信号触发来源枚举
    """具体信号来源（§34.4 各项展开）。"""

    THUMBS_UP = "thumbs_up"  # 用户点赞
    THUMBS_DOWN = "thumbs_down"  # 用户点踩
    ANSWER_MARKED_WRONG = "answer_marked_wrong"  # 回答被明确标记为错误
    CONCLUSION_CORRECTED = "conclusion_corrected"  # 最终结论被用户人工修正
    TOOL_REJECTED = "tool_rejected"  # 用户在审批环节拒绝了 Agent 调用某个工具
    REGENERATED = "regenerated"  # 用户不满意当前回答，点击了“重新生成”
    REPEATED_TOOL_CALL = "repeated_tool_call"  # Agent 陷入死循环，反复调用同一个工具
    ARG_VALIDATION_FAILED = "arg_validation_failed"  # Agent 生成的工具调用参数格式校验失败
    MAX_STEPS_REACHED = "max_steps_reached"  # Agent 思考/执行步数达到上限仍未完成任务
    APPROVAL_FREQUENTLY_REJECTED = "approval_frequently_rejected"  # 某类高危操作审批频繁被拒
    TEST_FAILED = "test_failed"  # 生成的代码未通过单元测试
    COMPILE_FAILED = "compile_failed"  # 生成的代码编译或语法检查报错
    CITATION_MISSING = "citation_missing"  # 回答中缺少必要的参考来源引用
    SCHEMA_VIOLATION = "schema_violation"  # 输出的 JSON/数据结构不符合预定义的 Schema
    SUCCESS_RATE_DROP = "success_rate_drop"  # 评测集上的任务成功率出现下降
    SAFETY_METRIC_DROP = "safety_metric_drop"  # 安全合规评测指标出现退化
    RECALL_DROP = "recall_drop"  # 知识库检索的召回率出现下降


@dataclass  # 使用 dataclass 自动生成 __init__、__repr__ 等基础方法
class EvolutionSignal:  # 定义单条进化信号的数据结构
    """
    一条进化信号。

    - kind / source：分类与来源
    - task_type：任务类型（如 "bug_fix"），用于聚合
    - evidence：关联证据（run_id、错误信息等）
    - agent_version / prompt_version / model_version：定位信号产生的版本上下文
    - confidence：信号可信度（0~1）
    """

    kind: SignalKind  # 必填字段：信号所属的大类
    source: SignalSource  # 必填字段：信号的具体触发来源
    task_type: str = ""  # 可选字段：任务类型标签，默认为空字符串
    evidence: dict[str, Any] = field(
        default_factory=dict
    )  # 可选字段：存储具体上下文（如 run_id），使用 field 避免可变默认参数陷阱
    agent_version: str = ""  # 可选字段：产生该信号时的 Agent 代码版本
    prompt_version: str = ""  # 可选字段：产生该信号时的提示词版本
    model_version: str = ""  # 可选字段：产生该信号时的底层大模型版本
    confidence: float = 1.0  # 可选字段：该信号的可信度权重，默认为 1.0（完全可信）

    def key(self) -> tuple[str, str, str]:  # 定义生成聚合键的方法，返回包含三个字符串的元组
        """聚合键：来源 + 任务类型 + 提示词版本（§34.5 聚合维度子集）。"""
        return (self.source.value, self.task_type, self.prompt_version)


def extract_signals_from_events(
    events: list[Any],
    *,
    run_id: str = "",
    task_type: str = "",
    prompt_version: str = "v1",
    model_version: str = "",
) -> list[EvolutionSignal]:
    """
    从真实的 RunEvent / HarnessEvent 事件流中自动抽取进化信号。

    支持 dict（{"event_type": ..., "payload": ...}）与对象（.event_type / .payload）两种形态，
    将运行期可观测事实（死循环熔断、工具失败、审批拒绝、测试失败、计划校验失败、步数超限）
    直接转化为 FailureMiner 可消费的 EvolutionSignal。
    """
    signals: list[EvolutionSignal] = []  # 收集从本次 Run 事件流中提取出的全部结构化进化信号

    def _emit(kind: SignalKind, source: SignalSource, detail: dict[str, Any]) -> None:
        """统一构造并追加一条 EvolutionSignal（自动附上 run_id 证据与分级置信度）。"""
        evidence = {"run_id": run_id, **detail}  # 将 run_id 与事件细节合并为可回溯证据字典
        signals.append(
            EvolutionSignal(
                kind=kind,  # 信号分类：DETERMINISTIC（客观失败）/ EXPLICIT（显式反馈）/ IMPLICIT（隐式异常）
                source=source,  # 精确来源枚举（供 FailureMiner 映射到疑似根因组件）
                task_type=task_type,  # 任务类型（作为聚合分组键之一）
                evidence=evidence,  # 审计证据载荷
                prompt_version=prompt_version,  # 当时生效的 Prompt 版本（用于精准定位哪一版退化）
                model_version=model_version,  # 当时使用的模型版本
                confidence=1.0 if kind == SignalKind.DETERMINISTIC else 0.85,  # 确定性失败置信度 1.0，隐式/行为信号 0.85
            )
        )

    for evt in events:  # 逐条扫描 RunEvent（数据库日志）或 HarnessEvent（内存事件）
        if isinstance(evt, dict):  # 兼容字典形态（如 JSON/API 返回的 Trace 事件）
            etype = str(evt.get("event_type") or evt.get("type") or "")
            payload = evt.get("payload") or {}
        else:  # 兼容 ORM / dataclass 对象形态
            etype = str(getattr(evt, "event_type", "") or "")
            payload = getattr(evt, "payload", None) or {}

        if etype == "agent.loop_detected":  # 1) Harness 检测到重复工具调用死循环熔断
            _emit(
                SignalKind.IMPLICIT,
                SignalSource.REPEATED_TOOL_CALL,
                {"fingerprint": payload.get("fingerprint"), "iteration": payload.get("iteration")},
            )
        elif etype == "approval.decided" and payload.get("approved") is False:  # 2) 人工审批驳回该次计划/工具执行
            _emit(
                SignalKind.EXPLICIT,
                SignalSource.TOOL_REJECTED,
                {"reason": payload.get("reason", "")},
            )
        elif etype == "tool.completed" and payload.get("ok") is False:  # 3) 工具调用返回失败（如参数校验错误或路径不存在）
            _emit(
                SignalKind.IMPLICIT,
                SignalSource.ARG_VALIDATION_FAILED,
                {
                    "tool_name": payload.get("tool_name"),
                    "result_preview": str(payload.get("result_preview") or "")[:200],  # 截断错误预览防证据过大
                },
            )
        elif etype == "node.completed" and payload.get("node") == "test_agent":  # 4) 单元测试节点执行完成
            if payload.get("passed") is False:  # 单测明确不通过 -> 确定性失败信号（1 次即可触发失败模式挖掘）
                _emit(
                    SignalKind.DETERMINISTIC,
                    SignalSource.TEST_FAILED,
                    {"node": "test_agent"},
                )
        elif etype == "node.completed" and payload.get("node") == "plan_verifier":  # 5) 计划校验节点执行完成
            if payload.get("valid") is False:  # 计划违反确定性校验规则（如越界路径/空步骤）-> 确定性 Schema 违规信号
                _emit(
                    SignalKind.DETERMINISTIC,
                    SignalSource.SCHEMA_VIOLATION,
                    {"node": "plan_verifier", "errors": payload.get("errors") or []},
                )
        elif etype == "node.failed" and payload.get("reason") == "max_iterations_reached":  # 6) 达到最大迭代轮数仍未收敛
            _emit(
                SignalKind.IMPLICIT,
                SignalSource.MAX_STEPS_REACHED,
                {"node": payload.get("node"), "iterations": payload.get("iterations")},
            )

    return signals  # 返回抽取出的全部进化信号，直接喂给 FailureMiner.mine()
