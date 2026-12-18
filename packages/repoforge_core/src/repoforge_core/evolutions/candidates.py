
from __future__ import annotations  # 开启延迟类型注解评估

from dataclasses import dataclass, field  # 导入数据类工具
from enum import StrEnum  # 导入字符串枚举基类
from typing import Any  # 导入任意类型注解
from uuid import UUID, uuid4  # 导入 UUID 类型和随机 UUID 生成函数


class CandidateType(StrEnum):  # 定义系统允许进化的三类对象层级（L1~L3）
    """可进化对象类型（§34.7，对应 L1~L3）。"""

    PROMPT = "prompt"  # L3 层：修改系统或规划器的提示词文本
    RETRIEVAL_POLICY = "retrieval_policy"  # L2 层：调整 RAG 检索参数（如 Top-K、混合检索权重）
    PROCEDURE_MEMORY = "procedure_memory"  # L1 层：沉淀具体的操作经验或规则记忆


class CandidateStatus(StrEnum):  # 定义候选补丁在生命周期中的所有可能状态
    """候选生命周期状态（与 §34.12 状态机对齐）。"""

    DISCOVERED = "discovered"  # 已发现问题（初始态）
    PROPOSED = "proposed"  # 已生成候选补丁方案
    EVALUATING = "evaluating"  # 正在离线评测集中跑分测试
    REJECTED = "rejected"  # 被拒绝（未通过离线门禁，或被人工审批否决）
    WAITING_APPROVAL = "waiting_approval"  # 已通过机器门禁，正在等待人类专家审批
    CANARY = "canary"  # 审批通过，正在生产环境中进行小流量灰度测试
    PROMOTED = "promoted"  # 灰度表现良好，已全量推广为生产环境默认版本
    ROLLED_BACK = "rolled_back"  # 灰度期间指标恶化，已紧急回滚到基线版本
    RETIRED = "retired"  # 功成身退，被更新的迭代版本替代而下线


@dataclass  # 使用 dataclass 定义候选补丁核心数据结构
class EvolutionCandidate:  # 单个版本化改进候选类
    """
    一个版本化改进候选。

    - candidate_type：类型（prompt/retrieval/procedure）
    - base_version：基线版本（回滚目标）
    - candidate_version：候选版本名
    - patch：具体变更（按类型不同结构不同，见 §34.7）
    - hypothesis_id：关联的改进假设
    - status：生命周期状态
    - content_hash：候选内容哈希（用于幂等与去重）
    """

    candidate_type: CandidateType  # 必填：候选补丁的类型
    base_version: str  # 必填：所基于的旧版本号（发生异常时回滚的目标）
    candidate_version: str  # 必填：新生成候选的版本号
    patch: dict[str, Any]  # 必填：具体的修改内容字典
    hypothesis_id: str = ""  # 可选：关联的假设 ID，保证每次修改都有据可查
    id: UUID = field(default_factory=uuid4)  # 自动生成的全局唯一 UUID
    status: CandidateStatus = CandidateStatus.DISCOVERED  # 当前生命周期状态，默认为 DISCOVERED
    content_hash: str = ""  # 内容哈希值，若初始化时未传入则会在 __post_init__ 中自动计算

    def __post_init__(self) -> None:  # dataclass 初始化完成后自动调用的钩子方法
        if not self.content_hash:  # 如果外部没有显式提供 content_hash
            import hashlib  # 局部导入哈希计算库
            import json  # 局部导入 JSON 序列化库

            blob = json.dumps(  # 将决定候选唯一性的核心字段序列化为标准 JSON 字符串
                {
                    "type": self.candidate_type.value,  # 候选类型
                    "base": self.base_version,  # 基线版本
                    "version": self.candidate_version,  # 候选版本
                    "patch": self.patch,  # 具体补丁内容
                },
                sort_keys=True,  # 强制对字典键排序，确保相同内容生成的 JSON 字符串完全一致
                ensure_ascii=False,  # 允许保留中文字符，不转义为 \uXXXX
                default=str,  # 遇到无法直接序列化的对象时自动转为字符串
            )
            self.content_hash = hashlib.sha256(blob.encode("utf-8")).hexdigest()  # 计算 UTF-8 字节流的 SHA-256 十六进制摘要，用于去重


# ═════════════════════════════════════════════════════════════════
# 候选工厂（§34.7 三种格式）
# ═════════════════════════════════════════════════════════════════


def prompt_candidate(  # 工厂函数 1：专门用于创建 Prompt 类型的候选补丁
    base_version: str,  # 基线提示词版本
    candidate_version: str,  # 新提示词版本
    before: str,  # 修改前的提示词片段
    after: str,  # 修改后的提示词片段
    hypothesis_id: str = "",  # 关联的假设 ID
) -> EvolutionCandidate:  # 返回标准化的 EvolutionCandidate 实例
    """创建 Prompt 候选（§34.7 Prompt 候选示例）。"""
    return EvolutionCandidate(
        candidate_type=CandidateType.PROMPT,  # 指定类型为 PROMPT
        base_version=base_version,  # 传入基线版本
        candidate_version=candidate_version,  # 传入新版本
        patch={"before": before, "after": after},  # 规范化 patch 结构为 before/after 对比格式
        hypothesis_id=hypothesis_id,  # 绑定假设 ID
    )


def retrieval_policy_candidate(  # 工厂函数 2：专门用于创建检索策略类型的候选补丁
    base_version: str,  # 基线检索配置版本
    candidate_version: str,  # 新检索配置版本
    parameters: dict[str, Any],  # 具体的检索参数字典（如 {"top_k": 10, "alpha": 0.7}）
    hypothesis_id: str = "",  # 关联的假设 ID
) -> EvolutionCandidate:  # 返回标准化的 EvolutionCandidate 实例
    """创建检索参数候选（§34.7 检索参数候选示例）。"""
    return EvolutionCandidate(
        candidate_type=CandidateType.RETRIEVAL_POLICY,  # 指定类型为 RETRIEVAL_POLICY
        base_version=base_version,  # 传入基线版本
        candidate_version=candidate_version,  # 传入新版本
        patch={"parameters": parameters},  # 规范化 patch 结构，将参数包裹在 parameters 键下
        hypothesis_id=hypothesis_id,  # 绑定假设 ID
    )


def procedure_memory_candidate(  # 工厂函数 3：专门用于创建程序经验记忆类型的候选补丁
    base_version: str,  # 基线记忆库版本
    candidate_version: str,  # 新记忆库版本
    scope: str,  # 该经验适用的任务范围或场景
    content: str,  # 具体的经验规则文本内容
    evidence_count: int,  # 支撑该经验的历史成功/失败样本数量
    confidence: float,  # 该经验的置信度评分
    hypothesis_id: str = "",  # 关联的假设 ID
) -> EvolutionCandidate:  # 返回标准化的 EvolutionCandidate 实例
    """创建程序经验候选（§34.7 程序经验候选示例）。"""
    return EvolutionCandidate(
        candidate_type=CandidateType.PROCEDURE_MEMORY,  # 指定类型为 PROCEDURE_MEMORY
        base_version=base_version,  # 传入基线版本
        candidate_version=candidate_version,  # 传入新版本
        patch={  # 规范化 patch 结构，包含经验范围、内容、证据数和置信度
            "scope": scope,
            "content": content,
            "evidence_count": evidence_count,
            "confidence": confidence,
        },
        hypothesis_id=hypothesis_id,  # 绑定假设 ID
    )
