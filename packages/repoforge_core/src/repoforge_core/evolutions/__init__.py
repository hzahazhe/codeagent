"""
自我进化系统（Controlled Self-Evolution）────────────────────────

对应设计文档 §34。核心：**不是**让 Agent 不受限制地修改自身代码，
而是建立一个受控优化闭环：

    收集运行数据 → 发现失败模式 → 生成改进候选 → 隔离评测
    → 安全检查 → 人工审批 → 低流量灰度 → 监控 → 推广/回滚

四个特征（§34.1）：
1. **有证据**：每次改进都来自实际失败、反馈或评测数据
2. **可验证**：新版本必须经过固定评测集和安全测试
3. **可回滚**：所有可进化对象都有版本，生产版本不可原地覆盖
4. **有人控制**：高影响改进需要审批，Agent 不能自行获得更高权限

本包组件：
- `signals.py` —— 进化信号（显式/隐式/确定性/评测四类）
- `mining.py` —— 失败模式挖掘 + 改进假设生成
- `candidates.py` —— 版本化改进候选（prompt/retrieval/procedure）
- `gates.py` —— 发布门禁 + 灰度 + 回滚
- `engine.py` —— 状态机 + 闭环编排

可进化对象（§34.2）：第一版只实现 L1（记忆经验）、L2（检索参数）、
L3（Prompt/模板）。L4/L5 不在范围内。

面试备考要点（包入口 Facade 模式）：
- 本文件作为 `repoforge_core.evolutions` 子系统的公共门面，将信号采集、
  失败挖掘、候选版本管理、发布门禁、规则落盘/回滚与引擎编排统一收敛导出。
- 通过 `__all__` 锁定对外接口契约，降低上层服务与内部目录重构之间的耦合。
"""

# ── 1. 改进候选管理：为每一次拟议优化赋予版本与生命周期状态 ────────
from repoforge_core.evolutions.candidates import (
    CandidateStatus,  # 候选状态枚举（如草稿、评测中、待审批、灰度中、已推广、已回滚）
    CandidateType,  # 候选类型枚举（对应可进化层级 L1 记忆、L2 检索参数、L3 Prompt/模板）
    EvolutionCandidate,  # 版本化改进候选数据模型（不可原地覆盖生产版本，保障可回滚）
)

# ── 2. 进化状态机与闭环编排引擎 ─────────────────────────────────────
from repoforge_core.evolutions.engine import (
    EvolutionEngine,  # 受控进化主引擎（串联采集→挖掘→生成→评测→门禁→发布全链路）
    EvolutionState,  # 进化闭环状态枚举（确保每个阶段按严格状态转移执行，不能跳步）
)

# ── 3. 安全不变量检查与发布门禁：防止退化或越权改动的最后防线 ───────
from repoforge_core.evolutions.gates import (
    PromotionGate,  # 晋级/发布门禁配置与决策模型（定义通过所需的指标提升与安全门槛）
    check_safety_invariants,  # 安全不变量校验函数（确保候选改动不触碰越权、红线或禁用项）
    evaluate_promotion_gate,  # 门禁评估函数（综合基准评测结果与安全检查判断是否允许上线）
)

# ── 4. 学习规则具象化、基准评测与回滚执行层 ─────────────────────────
from repoforge_core.evolutions.learn import (
    EvolutionSecurityError,  # 进化安全异常（候选触发权限越界、路径逃逸等安全红线时抛出）
    evaluate_retrieval_candidate_on_benchmark,  # 在固定检索基准集上隔离评测 L2 检索参数候选
    materialize_learned_rule,  # 将通过审批的改进候选落盘/生效为版本化学习规则
    rollback_learned_rule,  # 一键回滚已生效的学习规则，恢复到上一个稳定生产版本
)

# ── 5. 失败模式挖掘与假设生成 ───────────────────────────────────────
from repoforge_core.evolutions.mining import (
    FailureMiner,  # 失败挖掘器（从海量运行信号中聚类高频失败模式，做到"有证据"改进）
    ImprovementHypothesis,  # 改进假设模型（描述根因分析、拟修改对象及预期收益指标）
)

# ── 6. 运行信号抽象与事件提取：进化闭环的数据输入源头 ───────────────
from repoforge_core.evolutions.signals import (
    EvolutionSignal,  # 标准化进化信号模型（承载用户反馈、工具报错、评测低分等证据）
    SignalKind,  # 信号类别枚举（显式反馈 / 隐式行为 / 确定性失败 / 评测指标）
    SignalSource,  # 信号来源枚举（区分在线会话、CI 评测、人工标注等渠道）
    extract_signals_from_events,  # 事件流提取函数：从 Agent 执行事件日志中提炼结构化进化信号
)

# 显式声明本包公开 API 白名单，按业务流水线阶段分组排列，便于查阅和维护
__all__ = [
    # signals：阶段一 —— 运行数据与进化信号采集
    "EvolutionSignal",  # 进化信号实体
    "SignalKind",  # 信号类别枚举
    "SignalSource",  # 信号来源枚举
    "extract_signals_from_events",  # 从执行事件提取信号
    # mining：阶段二 —— 失败模式聚类与改进假设生成
    "FailureMiner",  # 失败模式挖掘器
    "ImprovementHypothesis",  # 改进假设模型
    # candidates：阶段三 —— 版本化改进候选建模
    "CandidateStatus",  # 候选状态枚举
    "CandidateType",  # 候选类型枚举
    "EvolutionCandidate",  # 改进候选对象
    # gates：阶段四 —— 安全校验与晋级门禁判定
    "PromotionGate",  # 发布门禁模型
    "check_safety_invariants",  # 安全不变量检查
    "evaluate_promotion_gate",  # 门禁综合评估
    # learn：阶段五 —— 隔离评测、规则生效与安全回滚
    "EvolutionSecurityError",  # 安全红线异常
    "evaluate_retrieval_candidate_on_benchmark",  # 检索候选基准评测
    "materialize_learned_rule",  # 学习规则具象化落盘
    "rollback_learned_rule",  # 学习规则安全回滚
    # engine：全局编排 —— 受控自我进化状态机引擎
    "EvolutionEngine",  # 进化主引擎
    "EvolutionState",  # 进化状态枚举
]
