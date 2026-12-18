"""
受控并行多智能体 DAG 执行器（Parallel DAG Executor）────────────────

将 `Coordinator` 编译出的不可变 `GraphFragment` 真正落地为可并发执行的运行时引擎，
严格贯彻三条一线多智能体治理铁律：
1. **拓扑波次并行 + 角色级并发信号量（`asyncio.Semaphore`）**：
   同波次无依赖冲突的子任务通过 `asyncio.gather` 并发执行，同时受 `RoleSpec.max_concurrency`
   限流保护（例如 `coding` 最多 2 并发、`research` 最多 3 并发），防止并发扇出打爆限流或竞争工作区；
2. **权限单调衰减（Monotonic Attenuation）**：
   每个子任务执行前，强制通过 `resolve_effective_permissions()` 计算
   `父 Run 权限 ∩ 角色 RoleSpec 权限 ∩ 子任务权限` 交集，子 Agent 永远无法提权；
3. **层级预算预留与真实扣减（Hierarchical Reservation）**：
   子任务额度来自 `Coordinator.validate_and_compile()` 预先扣减 `synthesis_reserve` 后创建的
   `BudgetReservation`，执行完毕按实际消耗调用 `reservation.consume(tokens_used)` 记账，
   保证父级汇总永远不会缺预算、子任务绝不超卖总预算。
"""

from __future__ import annotations  # 启用延迟求值类型注解

import asyncio  # 异步并发调度（gather + Semaphore 并发度限流）
from collections.abc import Awaitable, Callable  # 回调函数类型注解
from dataclasses import dataclass, field  # 轻量不可变上下文数据类
from typing import Any  # 动态结果字典类型

from repoforge_core.multiagent.coordinator import (
    CoordinationResult,
    Coordinator,
    DecompositionPlan,
    GraphFragment,
    SubTaskSpec,
)
from repoforge_core.multiagent.permissions import (
    EffectivePermissions,
    PermissionScope,
    resolve_effective_permissions,
)
from repoforge_core.multiagent.tasks import AgentTask, TaskStatus


@dataclass(frozen=True)  # 不可变上下文：下发给子任务执行器后不允许反向篡改权限与预算
class SubTaskExecutionContext:
    """单个子任务运行前由调度器装配好的安全上下文（含衰减后权限、预留预算与上游证据）。"""

    task: AgentTask  # 当前待执行的子任务实体
    effective_permissions: EffectivePermissions  # 经多层交集计算后的最终有效权限（只缩不扩）
    token_budget: int  # 该子任务获批的硬性 Token 预留上限
    dependency_outputs: dict[str, Any] = field(default_factory=dict)  # 已完成前置依赖的输出字典


# 子任务执行回调协议：接收安全上下文，异步返回 {"ok": bool, "tokens_used": int, ...}
SubTaskRunner = Callable[[SubTaskExecutionContext], Awaitable[dict[str, Any]]]
# 可选可观测事件发射回调：接收 (event_type, payload)
EventEmitter = Callable[[str, dict[str, Any]], Awaitable[None]]


class ParallelDAGExecutor:
    """
    受控并行 DAG 调度执行器。

    工作流：
    - 按拓扑波次（Wave）扫描 `fragment.tasks`：
      * 若某任务的前置依赖全部进入 `completed`，立即标记为 `READY` 并归入当前波次；
      * 若某任务的任一前置依赖已 `FAILED`/`CANCELLED`，直接将其级联标记为 `BLOCKED` 跳过执行；
    - 同一波次内的就绪任务在各自角色的 `asyncio.Semaphore(max_concurrency)` 约束下并发运行；
    - 全部波次结束后，调用 `Coordinator.summarize()` 生成带真实预算账单的 `CoordinationResult`。
    """

    def __init__(
        self,
        coordinator: Coordinator,  # 已加载 RoleSpec 的协调器（用于查并发度、角色工具与最终汇总）
        parent_permissions: PermissionScope,  # 父级 Run 授予的权限天花板（子任务只能在其子集内运行）
        *,
        emit: EventEmitter | None = None,  # 可选异步可观测事件回调
        default_concurrency: int = 2,  # 未配置角色并发度时的保守兜底上限
    ) -> None:
        self.coordinator = coordinator  # 保存协调器实例（提供角色配置表与最终汇总能力）
        self.parent_permissions = parent_permissions  # 保存父级 Run 授予的权限上限（交集运算基准）
        self._emit = emit  # 保存可选事件发射回调（用于向 run_events / SSE 推送并行调度进度）
        self.default_concurrency = max(1, default_concurrency)  # 兜底并发度至少为 1，防止非法 0 导致死锁

    async def _notify(self, event_type: str, payload: dict[str, Any]) -> None:
        """安全发射多智能体编排事件（观测回调异常绝不影响主业务调度）。"""
        if self._emit is None:  # 未注入事件发射器时直接静默返回
            return
        try:
            await self._emit(event_type, payload)  # 异步透传多智能体观测事件
        except Exception:  # noqa: BLE001 - 可观测失败不拖垮并行执行
            return

    def _effective_permissions_for(
        self, task: AgentTask, task_scope: PermissionScope | None = None
    ) -> EffectivePermissions:
        """计算单子任务的有效权限：`parent_run ∩ role_spec ∩ task_scope`（严格单调衰减）。"""
        # 按子任务所属角色查表取得 RoleSpec（未登记角色时退化为空权限最小集）
        role_spec = self.coordinator.role_specs.get(task.role)
        # 将角色的工具白名单与写文件标志封装为 PermissionScope
        role_scope = PermissionScope(
            tools=frozenset(role_spec.allowed_tools) if role_spec else frozenset(),
            write_allowed=bool(role_spec.writes_files) if role_spec else False,
        )
        # 组装多层权限字典，按“父级天花板 -> 角色最小权限 -> 子任务级裁剪”逐层取交集
        layers: dict[str, PermissionScope] = {
            "parent_run": self.parent_permissions,  # 第一层：父 Run 权限天花板
            "role_spec": role_scope,  # 第二层：角色最小权限白名单
        }
        if task_scope is not None:  # 可选第三层：子任务级进一步裁剪（例如限定只读）
            layers["task"] = task_scope
        # 返回附带逐层缩减审计轨迹的 EffectivePermissions（保证权限只降不升）
        return resolve_effective_permissions(layers)

    async def execute(
        self,
        fragment: GraphFragment,  # 经 Coordinator.validate_and_compile 校验编译的无环图片段
        runner: SubTaskRunner,  # 实际执行单个子任务的异步回调（如调用 AgentHarness）
        *,
        task_scopes: dict[str, PermissionScope] | None = None,  # 可选的逐子任务额外权限裁剪表
        reviewer_accepted: dict[str, bool] | None = None,  # 可选审查验收映射
    ) -> CoordinationResult:
        """按拓扑波次并发执行整个 DAG 图片段，返回结构化汇总报告。"""
        # 为每个角色预创建并发控制信号量（直接遵守 RoleSpec.max_concurrency）
        semaphores: dict[str, asyncio.Semaphore] = {}
        for role_name, spec in self.coordinator.role_specs.items():
            semaphores[role_name] = asyncio.Semaphore(max(1, int(spec.max_concurrency)))

        remaining: dict[str, AgentTask] = {t.client_id: t for t in fragment.tasks}  # 尚未结束的任务池
        completed: set[str] = set()  # 执行成功的任务 client_id 集合
        failed: set[str] = set()  # 执行失败或被上游阻塞的任务 client_id 集合
        results: dict[str, dict[str, Any]] = {}  # 各子任务执行结果表
        total_actual_tokens = 0  # 累计实际消耗 Token
        wave_count = 0  # 执行波次计数（用于可观测展示并行度收益）

        while remaining:
            # 1. 上游失败级联剪枝：若任意依赖已失败，当前任务直接置为 BLOCKED，不再浪费预算尝试
            blocked_ids = [
                cid
                for cid, t in remaining.items()
                if any(dep in failed for dep in t.dependencies)
            ]
            for cid in blocked_ids:
                blocked_task = remaining.pop(cid)
                blocked_task.status = TaskStatus.BLOCKED
                failed.add(cid)
                results[cid] = {
                    "ok": False,
                    "error": f"前置依赖执行失败，任务 {cid} 已跳过",
                    "tokens_used": 0,
                }

            if not remaining:
                break

            # 2. 收集当前波次全部前置依赖均已完成的就绪任务
            ready_tasks = [t for t in remaining.values() if t.is_ready(completed)]
            if not ready_tasks:  # 防御性兜底：理论上无环图不会走到这里，防止意外死锁
                for cid, stuck in list(remaining.items()):
                    stuck.status = TaskStatus.FAILED
                    failed.add(cid)
                    results[cid] = {"ok": False, "error": "依赖未就绪，调度中止", "tokens_used": 0}
                break

            wave_count += 1
            for t in ready_tasks:
                remaining.pop(t.client_id, None)
                t.status = TaskStatus.READY

            async def _run_one(task: AgentTask, current_wave: int = wave_count) -> tuple[str, dict[str, Any]]:
                """在角色信号量与权限/预算硬护栏下执行单个子任务。"""
                sem = semaphores.setdefault(task.role, asyncio.Semaphore(self.default_concurrency))
                effective = self._effective_permissions_for(
                    task, (task_scopes or {}).get(task.client_id)
                )
                # 从账本读取该子任务专属的预留预算凭证
                ledger = fragment.budget_ledger
                reservation = ledger._reservations.get(task.client_id) if ledger else None
                allowed_budget = reservation.remaining if reservation is not None else task.token_budget

                # 仅注入该子任务显式声明的前置依赖输出（最小上下文暴露，防止无关数据污染）
                dep_outputs = {
                    dep: results.get(dep, {}) for dep in task.dependencies if dep in results
                }
                ctx = SubTaskExecutionContext(
                    task=task,
                    effective_permissions=effective,
                    token_budget=allowed_budget,
                    dependency_outputs=dep_outputs,
                )

                async with sem:  # 受角色最大并发度约束
                    task.status = TaskStatus.RUNNING
                    await self._notify(
                        "multiagent.subtask_started",
                        {
                            "wave": current_wave,
                            "client_id": task.client_id,
                            "role": task.role,
                            "token_budget": allowed_budget,
                            "allowed_tools": sorted(effective.result.tools),
                        },
                    )
                    try:
                        out = await runner(ctx)
                        if not isinstance(out, dict):
                            out = {"ok": False, "error": "子任务返回了非字典结果"}
                    except Exception as exc:  # noqa: BLE001 - 单子任务异常隔离，绝不崩溃整个波次
                        out = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "tokens_used": 0}

                    # 结算该子任务的实际 Token 消耗（受预留余额钳位保护）
                    used_tokens = int(out.get("tokens_used", 0) or 0)
                    if reservation is not None and used_tokens > 0:
                        reservation.consume(used_tokens)

                    ok = bool(out.get("ok", False))
                    task.status = TaskStatus.COMPLETED if ok else TaskStatus.FAILED
                    await self._notify(
                        "multiagent.subtask_completed",
                        {
                            "wave": current_wave,
                            "client_id": task.client_id,
                            "role": task.role,
                            "ok": ok,
                            "tokens_used": used_tokens,
                        },
                    )
                    return task.client_id, out

            # 3. 同一波次的全部就绪子任务真正并发执行
            wave_outcomes = await asyncio.gather(*(_run_one(t) for t in ready_tasks))
            for cid, out in wave_outcomes:
                results[cid] = out
                total_actual_tokens += int(out.get("tokens_used", 0) or 0)
                if out.get("ok"):
                    completed.add(cid)
                else:
                    failed.add(cid)

        # 4. 委托 Coordinator 统一审计汇总并回填真实预算账本快照
        summary = self.coordinator.summarize(
            fragment.tasks, results, reviewer_accepted=reviewer_accepted
        )
        ledger_info = fragment.budget_ledger.to_dict() if fragment.budget_ledger else {}
        summary.budget_summary = {
            **ledger_info,
            "actual_tokens_used": total_actual_tokens,
            "waves": wave_count,
            "fragment_hash": fragment.content_hash,
        }
        return summary


def build_coding_decomposition(
    goal: str,  # 顶层任务目标
    changes: list[dict[str, Any]],  # 人工已批准计划中的 changes 文件变更列表
    *,
    root_budget: int = 120_000,  # 本次并行编码阶段的总预算池
    synthesis_reserve: int = 15_000,  # 为最终审查与汇总锁定的保底预留预算
) -> DecompositionPlan:
    """
    将人工已批准的多文件修改计划编译为 `DecompositionPlan`（每个独立文件对应一个受控 `coding` 子任务）。

    支持变更项通过可选字段 `depends_on` 声明文件间依赖（例如测试文件依赖业务文件）；
    无相互依赖的多个文件会自动落在同一拓扑波次并行修改，缩短端到端交付延迟。
    """
    # 按文件路径保序去重，避免多个子任务并发写同一个文件造成竞态覆盖
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in changes:
        if not isinstance(item, dict):  # 忽略非字典类型的脏条目
            continue
        # 统一分隔符为正斜杠并去除首尾空白
        path = str(item.get("path") or "").replace("\\", "/").strip()
        # 剥离多余的 "./" 前缀，确保同一路径不会因格式不同被拆成两个子任务
        while path.startswith("./"):
            path = path[2:]
        if not path:  # 跳过无路径的无效条目
            continue
        # 将指向同一文件的多条修改说明归并到同一个子任务组下
        grouped.setdefault(path, []).append(item)

    if not grouped:  # 兜底保护：至少需要 1 个合法文件才能拆解 DAG
        raise ValueError("build_coding_decomposition 需要至少 1 个有效文件变更项")

    # 取出全部去重后的目标文件路径列表，并为每个文件分配确定性的 client_id（code-1, code-2...）
    paths = list(grouped.keys())
    path_to_cid = {path: f"code-{idx}" for idx, path in enumerate(paths, start=1)}
    # 将可分配净预算均分给所有子任务，确保总预留严格 <= root_budget - synthesis_reserve
    allocatable = max(root_budget - synthesis_reserve, len(paths))
    per_task_budget = max(1, allocatable // len(paths))

    # 逐文件构造 SubTaskSpec，绑定角色、变更指令、跨文件依赖与独立预算
    specs: list[SubTaskSpec] = []
    for path, items in grouped.items():
        cid = path_to_cid[path]  # 当前文件的子任务唯一标识
        # 汇总该文件涉及的所有操作类型（如 modify / create）并排序保证输出稳定
        actions = sorted({str(i.get("action") or "modify") for i in items})
        # 合并指向该文件的所有变更描述，指导子 Agent 一次改全
        descriptions = "; ".join(
            str(i.get("description") or "").strip() for i in items if str(i.get("description") or "").strip()
        )
        # 解析可选的 depends_on 字段（支持引用前置文件路径或 client_id，自动忽略自环与未知项）
        deps: list[str] = []
        for i in items:
            raw_deps = i.get("depends_on") or []  # 读取依赖声明（可为单个字符串或列表）
            if isinstance(raw_deps, str):  # 兼容单字符串简写形式
                raw_deps = [raw_deps]
            for d in raw_deps:
                # 规范化依赖项路径格式
                norm_d = str(d).replace("\\", "/").strip()
                while norm_d.startswith("./"):
                    norm_d = norm_d[2:]
                # 优先按文件路径反查 client_id，也兼容直接传 client_id（如 "code-1"）
                dep_cid = path_to_cid.get(norm_d) or (norm_d if norm_d in path_to_cid.values() else None)
                # 过滤自环与重复依赖，保持依赖元组干净合法
                if dep_cid and dep_cid != cid and dep_cid not in deps:
                    deps.append(dep_cid)

        # 组装单个不可变子任务规格并加入清单
        specs.append(
            SubTaskSpec(
                client_id=cid,
                role="coding",  # 绑定到受控编码角色（受 CODING_AGENT.max_concurrency=2 限制）
                objective=(
                    f"只修改目标文件 `{path}`（action={'/'.join(actions)}）。\n"
                    f"具体变更要求：{descriptions or goal}\n"
                    "严禁触碰除本文件之外的其它任何文件！"
                ),
                dependencies=tuple(deps),  # 依赖元组为空时自动进入第一波次并行执行
                output_schema="CodeChangeReport",  # 约定产物 Schema 名称
                token_budget=per_task_budget,  # 该子任务获批的专属 Token 预算上限
            )
        )

    # 封装为不可变 DecompositionPlan，交由 Coordinator.validate_and_compile 做无环与权限校验
    return DecompositionPlan(goal=goal, tasks=tuple(specs))
