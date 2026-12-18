"""
多智能体总控协调器（Coordinator，§14）──────────────────────────────────

负责将复杂顶层目标拆解为带依赖关系的子任务计划（`DecompositionPlan`），
经过全量安全与无环校验后编译为不可变 `GraphFragment`（附带内容哈希与 `BudgetLedger`
层级预算预留账本），交由 `ParallelDAGExecutor`（`multiagent/executor.py`）在
LangGraph `coding_agent` 节点内按拓扑波次受控并发执行，并在完工后统一调用
`summarize()` 输出可审计的 `CoordinationResult` 汇总报告。
"""

from __future__ import annotations  # 启用延迟类型注解

import hashlib  # 导入 hashlib 用于计算计划内容的 SHA-256 哈希值
import json  # 导入 json 用于将计划规范化序列化以生成稳定哈希
from dataclasses import dataclass, field  # 导入 dataclass 和 field
from typing import Any  # 导入 Any 类型
from uuid import uuid4  # 导入 uuid4 用于生成随机全局唯一任务 ID

from repoforge_core.multiagent.permissions import (  # 从权限模块导入预算账本和权限集合类
    BudgetLedger,  # 预算账本
    PermissionScope,  # 权限集合
)
from repoforge_core.multiagent.profiles import RoleSpec  # 从角色模块导入角色规格类
from repoforge_core.multiagent.tasks import (  # 从任务模块导入任务实体和状态枚举
    AgentTask,
    TaskStatus,
)
from repoforge_core.shared.domain.errors import ValidationError  # 导入自定义领域校验异常类

# ═════════════════════════════════════════════════════════════════
# 数据模型
# ═════════════════════════════════════════════════════════════════


@dataclass(frozen=True)  # 不可变数据类：子任务规划条目
class SubTaskSpec:  # 定义拆解计划中的单个子任务规格
    client_id: str  # 计划内的引用标识符（如 "task-1"），供其他任务声明依赖
    role: str  # 指定执行该子任务的角色名
    objective: str  # 子任务的具体目标描述
    dependencies: tuple[str, ...] = ()  # 依赖的其他子任务 client_id 元组
    output_schema: str = ""  # 期望输出的数据结构 Schema 描述
    token_budget: int = 0  # 为该子任务申请的 Token 预算


@dataclass(frozen=True)  # 不可变数据类：完整拆解计划
class DecompositionPlan:  # 定义协调者生成的结构化任务拆解计划
    goal: str  # 用户的原始顶层目标
    tasks: tuple[SubTaskSpec, ...]  # 拆解出的所有子任务规格元组


@dataclass  # 可变数据类：编译后的可执行图片段
class GraphFragment:  # 定义经过校验并编译生成的临时子图版本
    content_hash: str  # 计划内容的稳定哈希值，用于去重、缓存或版本比对
    tasks: list[AgentTask] = field(default_factory=list)  # 编译生成的运行时 AgentTask 对象列表
    edges: dict[str, tuple[str, ...]] = field(default_factory=dict)  # 依赖边映射表：{子任务ID: (前置依赖ID, ...)}
    budget_ledger: BudgetLedger | None = None  # 绑定到该图片段的预算预留账本实例

    def to_dict(self) -> dict[str, Any]:  # 将图片段摘要序列化为字典
        return {  # 返回摘要信息
            "content_hash": self.content_hash,  # 图版本哈希
            "task_count": len(self.tasks),  # 包含的子任务总数
            "edges": {k: list(v) for k, v in self.edges.items()},  # 将依赖元组转为列表以便 JSON 序列化
        }


@dataclass  # 数据类：最终汇总报告
class CoordinationResult:  # 定义协调者对整个多智能体执行结果的最终审计汇总
    completed: list[str]  # 真正完成并通过验证的任务 client_id 列表
    evidence: dict[str, Any]  # 已完成任务对应的输出证据字典：{client_id: 结果载荷}
    uncompleted: list[str]  # 执行失败或未完成的任务 client_id 列表
    unresolved_questions: list[str]  # 未解决的冲突或审查打回项列表
    budget_summary: dict[str, Any]  # 最终预算消耗汇总字典


# ═════════════════════════════════════════════════════════════════
# Coordinator
# ═════════════════════════════════════════════════════════════════


class Coordinator:  # 定义多智能体协调器核心类
    def __init__(  # 构造函数，初始化协调器配置
        self,
        role_specs: dict[str, RoleSpec] | None = None,  # 可选的角色注册表字典
        max_subtasks: int = 20,  # 单次计划允许拆解的最大子任务数量上限，默认 20
        max_depth: int = 3,  # 允许的最大任务委派嵌套深度上限，默认 3
    ) -> None:
        self.role_specs = role_specs or {}  # 保存角色注册表，若未传入则初始化为空字典
        self.max_subtasks = max_subtasks  # 保存最大子任务数限制
        self.max_depth = max_depth  # 保存最大委派深度限制

    # ── 拆分 ────────────────────────────────────────────

    def decompose(self, goal: str, tasks: list[SubTaskSpec]) -> DecompositionPlan:  # 规范化并初步校验任务拆解计划
        if not goal.strip():  # 检查顶层目标是否为空或仅包含空白字符
            raise ValidationError("目标不能为空")  # 抛出校验异常
        if not tasks:  # 检查子任务列表是否为空
            raise ValidationError("至少需要一个子任务")  # 抛出校验异常
        if len(tasks) > self.max_subtasks:  # 检查子任务数量是否超出配置的上限
            raise ValidationError(f"子任务数量 {len(tasks)} 超过上限 {self.max_subtasks}")  # 抛出超限异常
        return DecompositionPlan(goal=goal, tasks=tuple(tasks))  # 将任务列表转为不可变元组并封装为 DecompositionPlan 返回

    # ── 校验与编译 ──────────────────────────────────────

    def validate_and_compile(  # 核心方法：对拆解计划进行全量安全校验并编译为 GraphFragment
        self,
        plan: DecompositionPlan,  # 待校验的拆解计划
        root_budget: int,  # 父级/根运行环境提供的总预算
        parent_permissions: PermissionScope,  # 父级运行环境授予的权限边界
        synthesis_reserve: int = 0,  # 需要为最终汇总阶段预留的预算额度
    ) -> GraphFragment:
        # 1. 数量校验
        if len(plan.tasks) > self.max_subtasks:  # 再次校验任务总数是否超过上限（防止绕过 decompose 直接传入 plan）
            raise ValidationError(f"子任务数量超过上限 {self.max_subtasks}")  # 抛出校验异常

        # 2. client_id 唯一性校验
        ids = [t.client_id for t in plan.tasks]  # 提取所有子任务的 client_id 列表
        if len(ids) != len(set(ids)):  # 通过集合去重后的长度对比，检测是否存在重复的 client_id
            raise ValidationError("子任务 client_id 重复")  # 抛出重复 ID 异常

        id_set = set(ids)  # 将所有合法的 client_id 存入集合，用于后续 O(1) 复杂度的存在性查询

        # 3. 依赖存在性 + 无环校验
        for t in plan.tasks:  # 遍历每个子任务
            for dep in t.dependencies:  # 遍历该子任务声明的每一个前置依赖 ID
                if dep not in id_set:  # 如果依赖的任务 ID 不在当前计划的任务集合中（悬空引用）
                    raise ValidationError(f"任务 {t.client_id} 依赖了不存在的任务 {dep}")  # 抛出依赖不存在异常
        self._check_acyclic(plan)  # 调用拓扑排序算法检测整个依赖图是否存在循环依赖

        # 4. 角色合法性校验
        for t in plan.tasks:  # 遍历每个子任务
            if t.role not in self.role_specs:  # 检查子任务指定的角色是否存在于已注册的 role_specs 中
                raise ValidationError(f"未知角色 {t.role}（client_id={t.client_id}）")  # 抛出未知角色异常

        # 5. 输出 schema 有效性校验
        for t in plan.tasks:  # 遍历每个子任务
            if not t.output_schema or not t.output_schema.strip():  # 检查是否明确定义了非空的输出数据结构规范
                raise ValidationError(f"任务 {t.client_id} 缺少 output_schema")  # 抛出缺少输出规范异常

        # 6. 写权限边界校验
        for t in plan.tasks:  # 遍历每个子任务
            spec = self.role_specs[t.role]  # 获取该子任务对应角色的 RoleSpec 配置
            if spec.writes_files and not parent_permissions.write_allowed:  # 如果该角色需要写文件，但父级环境禁止写文件
                raise ValidationError(  # 抛出越权异常，阻止权限放大
                    f"任务 {t.client_id}（角色 {t.role}）需要写权限，但父 Run 未授予"
                )

        # 7. 预算配额与预留校验
        budget = BudgetLedger(root_total=root_budget, synthesis_reserve=synthesis_reserve)  # 初始化根预算账本并扣除汇总预留
        for t in plan.tasks:  # 遍历每个子任务
            if t.token_budget <= 0:  # 检查每个子任务的预算是否为正整数
                raise ValidationError(f"任务 {t.client_id} 的 token_budget 必须为正")  # 抛出无效预算异常
            if budget.reserve(t.client_id, t.token_budget) is None:  # 尝试从账本中为该子任务预留预算，若返回 None 说明余额不足
                raise ValidationError(f"预算不足：为 {t.client_id} 预留 {t.token_budget} 失败")  # 抛出预算超支异常

        # 8. 编译成运行时 AgentTask 列表
        compiled: list[AgentTask] = []  # 初始化编译后的任务列表
        for t in plan.tasks:  # 遍历通过所有校验的子任务规格
            compiled.append(  # 实例化运行时 AgentTask 对象并加入列表
                AgentTask(
                    id=uuid4(),  # 生成全局唯一的系统内部 UUID
                    client_id=t.client_id,  # 保留计划中的客户端引用 ID
                    role=t.role,  # 绑定执行角色
                    title=t.client_id,  # 默认使用 client_id 作为任务标题
                    objective=t.objective,  # 填入具体任务目标
                    dependencies=t.dependencies,  # 填入前置依赖关系
                    expected_output_schema=t.output_schema,  # 填入期望输出规范
                    token_budget=t.token_budget,  # 填入已获批的预算额度
                    status=TaskStatus.CREATED,  # 设置初始状态为 CREATED
                )
            )

        edges = {t.client_id: t.dependencies for t in plan.tasks}  # 构建任务依赖邻接映射表
        fragment = GraphFragment(  # 组装最终的 GraphFragment 图片段对象
            content_hash=_content_hash(plan),  # 计算整个计划的 SHA-256 内容哈希作为版本指纹
            tasks=compiled,  # 挂载编译后的任务列表
            edges=edges,  # 挂载依赖边关系
            budget_ledger=budget,  # 挂载已完成预留扣减的预算账本
        )
        return fragment  # 返回校验通过且编译完成的图片段

    # ── 完成汇总 ─────────────────────────────────────────

    def summarize(  # 核心方法：核验执行结果并生成最终交付报告
        self,
        tasks: list[AgentTask],  # 计划中的所有子任务列表
        results: dict[str, dict[str, Any]],  # 各子任务的执行结果字典：{client_id: 结果数据}
        reviewer_accepted: dict[str, bool] | None = None,  # 可选的审查员验收结果映射：{client_id: 是否通过}
    ) -> CoordinationResult:
        reviewer_accepted = reviewer_accepted or {}  # 若未提供审查记录则初始化为空字典
        completed: list[str] = []  # 记录确认通过的任务 ID 列表
        uncompleted: list[str] = []  # 记录未完成或失败的任务 ID 列表
        unresolved: list[str] = []  # 记录未解决争议/审查打回的描述列表

        for task in tasks:  # 遍历所有子任务进行逐一核验
            result = results.get(task.client_id, {})  # 获取该任务的执行返回结果，不存在则为空字典
            ok = result.get("ok", False)  # 检查结果中的 "ok" 状态标记，默认为 False
            if not ok:  # 如果任务未标记为成功
                uncompleted.append(task.client_id)  # 归入未完成列表
                continue  # 跳过后续检查，处理下一个任务
            # 独立审查门禁：如果任务本身是 review 角色，或该任务在审查清单中
            if task.role == "review" or task.client_id in reviewer_accepted:  # 判断是否需要经过 Reviewer 验收确认
                accepted = reviewer_accepted.get(task.client_id, True)  # 获取审查通过状态（若未显式记录则默认 True）
                if not accepted:  # 如果审查员明确拒绝（accepted 为 False）
                    unresolved.append(f"review 未接受：{task.client_id}")  # 将打回原因记录到未解决列表
                    continue  # 不计入已完成，处理下一个任务
            completed.append(task.client_id)  # 所有核验通过，正式将该任务记入已完成列表

        return CoordinationResult(  # 构造并返回结构化的最终汇总结果
            completed=completed,  # 已完成任务列表
            evidence={cid: results.get(cid, {}) for cid in completed},  # 仅提取已完成任务的结果作为有效证据
            uncompleted=uncompleted,  # 未完成任务列表
            unresolved_questions=unresolved,  # 未解决审查项列表
            budget_summary={},  # 预算汇总占位（由上层运行时填入实际消耗）
        )

    # ── 内部方法 ────────────────────────────────────────

    def _check_acyclic(self, plan: DecompositionPlan) -> None:  # 使用 Kahn 拓扑排序算法检测有向图是否存在环
        tasks = list(plan.tasks)  # 将任务元组转为列表
        indegree = {t.client_id: 0 for t in tasks}  # 初始化每个节点的入度（前置依赖数量）为 0
        dependents: dict[str, list[str]] = {t.client_id: [] for t in tasks}  # 初始化邻接表：记录每个任务被哪些后续任务所依赖

        for t in tasks:  # 遍历所有任务构建图结构
            for dep in t.dependencies:  # 遍历当前任务 t 依赖的前置任务 dep
                indegree[t.client_id] += 1  # 当前任务 t 的入度加 1
                dependents[dep].append(t.client_id)  # 将 t 加入 dep 的下游依赖者列表中

        queue = [cid for cid, deg in indegree.items() if deg == 0]  # 找出所有入度为 0 的起始节点（无前置依赖）放入队列
        visited = 0  # 记录拓扑排序过程中成功访问的节点计数
        while queue:  # 当队列不为空时循环处理
            node = queue.pop()  # 弹出一个入度为 0 的节点
            visited += 1  # 已处理节点数加 1
            for child in dependents[node]:  # 遍历所有依赖该节点的下游任务
                indegree[child] -= 1  # 将下游任务的入度减 1（相当于移除当前依赖边）
                if indegree[child] == 0:  # 如果下游任务的入度降为 0（所有前置依赖均已满足）
                    queue.append(child)  # 将该下游任务加入队列

        if visited != len(tasks):  # 如果最终访问的节点总数小于计划任务总数，说明存在入度永远无法降为 0 的环状结构
            raise ValidationError("任务依赖图存在循环依赖")  # 抛出循环依赖异常


def _content_hash(plan: DecompositionPlan) -> str:  # 计算拆解计划确定性内容哈希的辅助函数
    blob = json.dumps(  # 将计划核心字段序列化为规范化的 JSON 字符串
        {  # 构造参与哈希计算的字典（刻意排除 token_budget 等非结构性运行参数）
            "goal": plan.goal,  # 顶层目标
            "tasks": [  # 按顺序提取每个子任务的结构化定义
                {
                    "client_id": t.client_id,  # 任务 ID
                    "role": t.role,  # 执行角色
                    "objective": t.objective,  # 任务目标
                    "dependencies": list(t.dependencies),  # 依赖列表
                    "output_schema": t.output_schema,  # 输出规范
                }
                for t in plan.tasks
            ],
        },
        sort_keys=True,  # 强制对字典键按字母排序，确保相同内容生成的 JSON 字符串字节完全一致
        ensure_ascii=False,  # 保留中文字符原样输出，避免转义差异
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()  # 对 UTF-8 编码的 JSON 字节流计算 SHA-256 哈希并返回十六进制字符串


# ═════════════════════════════════════════════════════════════════
# 便捷工厂
# ═════════════════════════════════════════════════════════════════


def create_coordinator(  # 创建 Coordinator 实例的便捷工厂函数
    role_specs: dict[str, RoleSpec] | None = None,  # 可选的角色注册表
    max_subtasks: int = 20,  # 最大子任务数限制
) -> Coordinator:
    return Coordinator(role_specs=role_specs or {}, max_subtasks=max_subtasks)  # 实例化并返回 Coordinator 对象
