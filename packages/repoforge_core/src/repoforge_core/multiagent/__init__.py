"""
多智能体协作层（Multi-Agent Orchestration，§14）对外统一导出门面。

【架构背景】
现代企业级 Agent 在面对复杂研发任务时，需要由顶层协调者（Coordinator）将目标拆解为
受控有向无环图（DAG），按拓扑波次并行调度专业子 Agent（Research / Planning / Coding /
Test / Review），并由权限单调衰减（交集）与层级预算预留（Reservation）兜底防失控。
"""

# 启用 PEP 563 延迟类型注解求值
from __future__ import annotations

# 1. 导出核心编排器与数据契约
from repoforge_core.multiagent.coordinator import (
    CoordinationResult,
    Coordinator,
    DecompositionPlan,
    GraphFragment,
    SubTaskSpec,
    create_coordinator,
)

# 2. 导出受控并行 DAG 运行时执行器与多文件编码计划拆解工厂
from repoforge_core.multiagent.executor import (
    ParallelDAGExecutor,
    SubTaskExecutionContext,
    build_coding_decomposition,
)

# 3. 导出权限单调衰减（交集）与层级预算预留账本
from repoforge_core.multiagent.permissions import (
    BudgetLedger,
    BudgetReservation,
    BudgetView,
    EffectivePermissions,
    PermissionScope,
    resolve_effective_permissions,
)

# 4. 导出内置 6 类多智能体角色配置规范
from repoforge_core.multiagent.profiles import (
    CODING_AGENT,
    COORDINATOR_AGENT,
    PLANNING_AGENT,
    RESEARCH_AGENT,
    REVIEW_AGENT,
    ROLE_SPECS,
    TEST_AGENT,
    RoleSpec,
    default_role_specs,
)

# 5. 导出任务状态机、结构化消息契约与产物引用模型
from repoforge_core.multiagent.tasks import (
    AgentMessage,
    AgentTask,
    ArtifactRef,
    MessageType,
    TaskStatus,
    allowed_types_for,
)

__all__ = [
    "CODING_AGENT",
    "COORDINATOR_AGENT",
    "PLANNING_AGENT",
    "RESEARCH_AGENT",
    "REVIEW_AGENT",
    "ROLE_SPECS",
    "TEST_AGENT",
    "AgentMessage",
    "AgentTask",
    "ArtifactRef",
    "BudgetLedger",
    "BudgetReservation",
    "BudgetView",
    "CoordinationResult",
    "Coordinator",
    "DecompositionPlan",
    "EffectivePermissions",
    "GraphFragment",
    "MessageType",
    "ParallelDAGExecutor",
    "PermissionScope",
    "RoleSpec",
    "SubTaskExecutionContext",
    "SubTaskSpec",
    "TaskStatus",
    "allowed_types_for",
    "build_coding_decomposition",
    "create_coordinator",
    "default_role_specs",
    "resolve_effective_permissions",
]
