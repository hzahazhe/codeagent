"""
Agent Loop 执行模型 ──────────────────────────────────────────────

设计文档 §7 定义了两个核心概念：

1. **七阶段模型**（§7.5）——把一次 Agent 的"思考→行动"循环统一抽象为七个阶段：

   ```
   Perceive → Contextualize → Decide → Act → Observe → Verify → Stop/Continue
   ```

   每个阶段都产生可追踪事件，并允许 Harness Middleware 介入，
   但 Middleware **不能修改不可变安全策略**（权限、预算、沙箱）。

2. **Loop 策略**（§7.6）——不同任务类型选择不同的"循环节奏"：

   | 策略            | 适用场景                 | 特点                                   |
   |----------------|--------------------------|----------------------------------------|
   | `react`        | 开放式探索、短工具链      | 思考一次、行动一次、观察后继续            |
   | `plan_execute` | 多步骤且依赖明确          | 先生成计划，再逐步执行和修订              |
   | `reflect_verify`| 高正确性任务             | 执行结果经独立验证或反思                 |
   | `direct_tool`  | 已知工具和参数的简单任务  | 减少模型轮次和成本                       |
   | `graph_node`   | 由 AgentGraph 调度的子任务 | 受节点输入、输出和预算约束               |

本模块提供：

- `LoopPhase` / `LoopTransition`：阶段与转移的数据结构
- `AgentLoop` Protocol：策略必须实现的统一接口（§7.6）
- 五个具体策略类：`ReactLoop` / `PlanExecuteLoop` / `ReflectVerifyLoop` /
  `DirectToolLoop` / `GraphNodeLoop`
- `LoopStrategyRegistry`：按名字查找策略

**职责边界**（§7.6 末）：
`AgentLoop` 只负责**单个 Agent 的动态决策**。跨节点依赖、并行和图级补偿
由 AgentGraph Runtime 负责；权限、资源和生命周期由 Agent Harness 负责。

【校招/面试学习要点】
1. Sans-I/O 状态机设计（决策层 vs 执行层解耦）：
   本模块所有 Loop 策略类都不直接发起大模型 HTTP 请求或执行工具 IO，
   只做纯状态推进：输入 `LoopState`，输出 `LoopTransition`（告诉外层 Harness 下一步干什么）。
   好处：策略可自由切换（策略模式）、无需 mock 复杂网络即可毫秒级单测、
   且权限/预算/审批/Checkpoint 由外层 Harness 统一兜底，防止策略层绕过安全红线。
2. 为什么用 `typing.Protocol`（PEP 544）而不是 `abc.ABC`？
   `Protocol` 是静态结构子类型（鸭子类型）：具体策略类无需显式继承接口类，
   只要实现相同的异步方法签名即可被类型检查器认可，降低继承树耦合。
3. 为什么 `LoopState` 可变而 `LoopEvent` / `LoopTransition` 不可变（`frozen=True`）？
   `LoopState` 是跨轮次持续演进的运行态上下文；`LoopEvent` 和 `LoopTransition` 是单步产出的事实快照，
   设为只读可防止被 Middleware 或订阅方意外篡改历史事件。
4. 五大策略核心差异速记：
   - `ReactLoop`：边想边做，短链路通用默认；
   - `PlanExecuteLoop`：先在 `CONTEXTUALIZE` 产计划再逐步执行，防长任务跑偏；
   - `ReflectVerifyLoop`：即使有答案也强制拦截进 `VERIFY` 由外部裁判验收；
   - `DirectToolLoop`：跳过模型 `DECIDE`，一步直调工具即完成，极速省 Token；
   - `GraphNodeLoop`：绑定上游/下游 Schema 与图级预算熔断，作为工作流子图节点运行。
"""

# 启用 PEP 563 延迟类型注解求值，支持类/方法注解中的前向引用与现代联合类型语法
from __future__ import annotations

# dataclass 声明结构化状态与事件；field(default_factory=...) 避免可变默认参数在实例间共享的经典陷阱
from dataclasses import dataclass, field
# StrEnum（Python 3.11+）使阶段枚举同时是字符串，可直接作为事件名、日志字段和 JSON 值
from enum import StrEnum
# Any 用于承载策略无关的通用消息/请求对象；Protocol 用于定义结构化鸭子类型接口（PEP 544）
from typing import Any, Protocol

# ═════════════════════════════════════════════════════════════════
# 七阶段模型
# ═════════════════════════════════════════════════════════════════


class LoopPhase(StrEnum):
    """
    Agent Loop 的七个阶段（设计文档 §7.5）。

    这些阶段构成一个"认知循环"的完整链路。不是每个策略都会
    显式经过所有七个阶段——比如 `direct_tool` 会跳过 Contextualize，
    `graph_node` 的 Perceive 来自图节点输入——但阶段名是统一的
    事件词汇表，让观测/追踪/评测能用同一套语言描述任何策略。
    """

    PERCEIVE = "perceive"  # 阶段 1：收集用户消息、事件、任务状态 → 标准化输入
    CONTEXTUALIZE = "contextualize"  # 阶段 2：组装历史、记忆、知识（或制定计划）→ 预算内上下文
    DECIDE = "decide"  # 阶段 3：调用模型，根据上下文 + 工具 schema → 产出最终回答或结构化行动
    ACT = "act"  # 阶段 4：执行 Tool/MCP/A2A 请求 → 得到原始执行结果
    OBSERVE = "observe"  # 阶段 5：将原始执行结果清洗/裁剪 → 规范化 Observation 写回上下文
    VERIFY = "verify"  # 阶段 6：对照目标、证据、当前状态做独立验收 → 通过 / 修订 / 失败
    STOP_CONTINUE = "stop_continue"  # 阶段 7：综合验证结果、步数与预算 → 决定完成、失败或进入下一轮


# frozen=True 保证事件对象一旦 emit 就不可修改，确保日志、SSE 推送与审计追踪看到完全一致的事实
@dataclass(frozen=True)
class LoopEvent:
    """
    一个阶段产生的可追踪事件（§7.5）。

    每个阶段结束时都会 emit 一个 LoopEvent，供 Harness Middleware、
    事件日志、SSE 推送消费。event_type 通常等于阶段名。
    """

    # 产生该事件的循环阶段
    phase: LoopPhase
    # 附带的上下文载荷（如工具数量、剩余步骤数、终止原因）；用 default_factory=dict 防止共享同一字典实例
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class LoopState:
    """
    Agent Loop 在运行期间的内部状态。

    这是一个"可变的执行上下文"，在七阶段之间传递。与数据库里的
    持久 RunState 不同——LoopState 只活在单次进程内，持久化由
    Harness 的 Checkpoint 机制负责（见 §7.1 状态机）。
    """

    # 当前阶段（观测用，初始从感知阶段 PERCEIVE 起步）
    phase: LoopPhase = LoopPhase.PERCEIVE
    # 上下文消息列表（system + user + assistant + tool 结果），每轮由 Harness 追加更新
    messages: list[Any] = field(default_factory=list)
    # 布尔标记：当前是否已经产出最终回答（由 Harness 解析模型响应后置 True）
    has_final_answer: bool = False
    # 最终回答正文内容
    final_answer: str = ""
    # 本轮待执行的工具调用队列（由 Decide 阶段产出，Harness 在 Act 阶段消费并清空）
    pending_tool_calls: list[Any] = field(default_factory=list)
    # 累计已执行的行动步数（用于触发 max_steps 熔断，防止无限循环）
    step_count: int = 0
    # 人工审批拦截标记：当工具触发高风险策略时置 True，促使 Loop 返回 WAIT_APPROVAL 暂停执行
    requires_approval: bool = False
    # 终止原因（在 stop_continue 阶段或 cancel 时填写，如 "final_answer" / "max_steps_exceeded"，None 表示尚未终止）
    termination_reason: str | None = None
    # 策略专属的扩展元数据字典（如 plan_execute 的 "plan"、reflect_verify 的 "verified"、graph_node 的 "node_budget"）
    metadata: dict[str, Any] = field(default_factory=dict)


# frozen=True 使单步转移结果不可变，作为策略向 Harness 发出的明确“控制指令”
@dataclass(frozen=True)
class LoopTransition:
    """
    Loop 策略的一次"步进"结果（§7.6 `next()` 的返回值）。

    用 transfer 字段告诉外层驱动接下来做什么：
    - CONTINUE：继续下一轮（还有工具要执行或观察）
    - COMPLETE：已有最终回答，可以结束
    - WAIT_APPROVAL：需要人工审批，暂停
    - FAILED：遇到不可恢复错误
    """

    # 控制流转移指令（取值为下方四个常量之一："continue" | "complete" | "wait_approval" | "failed"）
    transfer: str  # "continue" | "complete" | "wait_approval" | "failed"
    # 本步更新后的 LoopState（包含最新 phase、step_count、termination_reason 等）
    state: LoopState
    # 可选的文字原因说明（常见于 FAILED 等异常终止场景，便于报错与排障）
    reason: str | None = None
    # 可选的可观测事件，Harness 会将其写入事件流 / 推送给 SSE 客户端
    event: LoopEvent | None = None


# 转移类型常量（避免魔法字符串散落各处，便于 IDE 跳转和统一重构）
CONTINUE = "continue"  # 继续下一轮驱动（按 state.phase 决定调模型、调工具还是做验证）
COMPLETE = "complete"  # 任务正常完成，外层 Harness 收尾提交结果
WAIT_APPROVAL = "wait_approval"  # 遇到需人工确认的高危操作，挂起当前 Run 等待审批事件恢复
FAILED = "failed"  # 触发步数上限或预算耗尽等不可恢复条件，终止执行并标记失败


# ═════════════════════════════════════════════════════════════════
# AgentLoop 协议（§7.6）
# ═════════════════════════════════════════════════════════════════


class AgentLoop(Protocol):
    """
    Loop 策略接口（设计文档 §7.6 原样）。

    一个策略是"如何让单个 Agent 在七阶段里打转"的规则集合。
    Harness 持有策略实例，通过 `next()` 驱动它一步步前进；
    恢复/取消通过 `resume()` / `cancel()` 处理。

    为什么所有方法都声明为 `async def`？
    尽管内置策略目前大多是纯内存状态机，但在协议层保留异步签名，
    可以让未来需要异步查记忆/检索策略配置的自定义 Loop 无缝接入，不破坏调用方契约。
    """

    # 根据初始请求创建并初始化第一份 LoopState（对应 Perceive / Contextualize 起点）
    async def initialize(self, request: Any) -> LoopState: ...

    # 核心步进方法：根据当前 LoopState 决策下一阶段与转移指令（CONTINUE / COMPLETE / WAIT_APPROVAL / FAILED）
    async def next(self, state: LoopState) -> LoopTransition: ...

    # 断点恢复方法：从持久化的 Checkpoint 和外部恢复事件（如审批通过）重建 LoopState
    async def resume(self, checkpoint: Any, event: Any) -> LoopState: ...

    # 取消方法：响应外部取消信号（如用户中断或父任务取消），安全写入终止原因与收尾阶段
    async def cancel(self, state: LoopState, reason: str) -> None: ...


# ═════════════════════════════════════════════════════════════════
# 具体策略实现
# ═════════════════════════════════════════════════════════════════


class ReactLoop:
    """
    ReAct 策略——"思考一次、行动一次、观察后继续"（§7.6）。

    这是最经典、也是当前 Harness 默认行为的策略：每轮调用一次模型，
    模型要么返回工具调用（Act），要么返回最终回答（Complete）。
    它不预先规划，适合开放式探索和短工具链任务。

    名称由来：Reasoning + Acting，论文《ReAct》提出。
    """

    # 策略注册名（类属性），用于 LoopStrategyRegistry 注册与 Profile 的 `strategy: "react"` 匹配
    name = "react"

    def __init__(self, max_steps: int = 8) -> None:
        # 记录最大允许行动步数，默认 8 步，用于防止开放式探索陷入死循环
        self.max_steps = max_steps
        # initialize 初始化

    async def initialize(self, request: Any) -> LoopState:
        """Perceive + Contextualize：把请求标准化成初始 LoopState。"""
        # 创建全新空白的运行态上下文
        state = LoopState()
        # 初始完成后推进到 CONTEXTUALIZE，提示 Harness 组装系统提示词与历史上下文
        state.phase = LoopPhase.CONTEXTUALIZE
        # 初始消息由 Harness 填充，这里只做标准化（安全读取请求对象的 objective 字段，不存在则回退空串）
        state.metadata["objective"] = getattr(request, "objective", "")
        # 显式归零已执行步数
        state.step_count = 0
        # 返回初始化完毕的状态对象
        return state

    async def next(self, state: LoopState) -> LoopTransition:
        """
        Decide → Act → Observe → Verify → Stop/Continue 的一轮推进。

        注意：真正的模型调用和工具执行由 Harness 完成，策略只负责
        "判断下一步走哪个阶段"。所以这里的状态机是**决策层**，不是
        **执行层**——这保证了策略可替换、可单测，不耦合真实 IO。

        判定优先级（从高到低）：
        1. 步数超限 → FAILED（安全兜底优先）
        2. 已有最终答案 → COMPLETE
        3. 有待执行工具 → ACT（并递增 step_count）
        4. 需要人工审批 → WAIT_APPROVAL
        5. 其余情况 → DECIDE（驱动模型思考下一步）
        """
        # ── 1. 步数保护（熔断检查）──────────────────────────────────
        # 当已执行行动步数达到或超过上限时，强制失败退出，防止无限调用工具
        if state.step_count >= self.max_steps:
            state.termination_reason = "max_steps_exceeded"  # 写入标准化终止原因
            state.phase = LoopPhase.STOP_CONTINUE  # 切换到终止判断阶段
            return LoopTransition(
                transfer=FAILED,  # 通知 Harness 标记本次执行失败
                state=state,
                reason="max_steps_exceeded",  # 附带失败原因
                event=LoopEvent(LoopPhase.STOP_CONTINUE, {"reason": "max_steps_exceeded"}),
            )

        # ── 2. 已有最终回答 → 正常完成 ──────────────────────────────
        if state.has_final_answer:
            state.phase = LoopPhase.STOP_CONTINUE  # 进入收尾阶段
            state.termination_reason = "final_answer"  # 记录正常完成原因
            return LoopTransition(
                transfer=COMPLETE,  # 通知 Harness 结束循环并返回最终答案
                state=state,
                event=LoopEvent(LoopPhase.STOP_CONTINUE, {"reason": "final_answer"}),
            )

        # ── 3. 有待执行工具 → 进入 Act（Harness 执行后会回到 Observe）──
        if state.pending_tool_calls:
            state.phase = LoopPhase.ACT  # 切换到工具执行阶段
            state.step_count += 1  # 仅在真正准备执行一轮工具行动时递增步数计数
            return LoopTransition(
                transfer=CONTINUE,  # 告知 Harness 继续驱动（执行 pending_tool_calls）
                state=state,
                event=LoopEvent(
                    LoopPhase.ACT,
                    {"tool_count": len(state.pending_tool_calls)},  # 在事件中记录本轮并发工具数，便于观测
                ),
            )

        # ── 4. 需要人工审批 → 挂起暂停 ──────────────────────────────
        if state.requires_approval:
            state.phase = LoopPhase.ACT  # 审批通常卡在执行高危工具（Act）之前
            return LoopTransition(
                transfer=WAIT_APPROVAL,  # 通知 Harness 持久化 Checkpoint 并等待人工审批结果
                state=state,
                event=LoopEvent(LoopPhase.ACT, {"requires_approval": True}),
            )

        # ── 5. 既无工具、也无回答 → 仍需要 Decide（让 Harness 再调一次模型）──
        state.phase = LoopPhase.DECIDE  # 切换到决策阶段
        return LoopTransition(
            transfer=CONTINUE,  # 通知 Harness 调用大模型生成工具调用或最终答案
            state=state,
            event=LoopEvent(LoopPhase.DECIDE, {}),
        )

    async def resume(self, checkpoint: Any, event: Any) -> LoopState:
        """从 Checkpoint 恢复 LoopState（MVP：从字典还原）。"""
        # 构造新状态容器，避免复用脏内存对象
        state = LoopState()
        # 仅当 checkpoint 是字典快照时逐字段还原关键运行状态
        if isinstance(checkpoint, dict):
            state.messages = checkpoint.get("messages", [])  # 恢复历史对话与工具观察上下文
            state.step_count = checkpoint.get("step_count", 0)  # 恢复已消耗步数，防止恢复后重置步数绕过上限
            state.has_final_answer = checkpoint.get("has_final_answer", False)  # 恢复完成标志
            state.final_answer = checkpoint.get("final_answer", "")  # 恢复已有最终回答
        return state

    async def cancel(self, state: LoopState, reason: str) -> None:
        """取消：标记终止原因，供外层决定如何收尾。"""
        # 记录外部传入的取消原因（如 "user_cancelled" / "parent_cancelled"）
        state.termination_reason = reason
        # 将当前阶段切至 STOP_CONTINUE，标示循环已进入终态
        state.phase = LoopPhase.STOP_CONTINUE


class PlanExecuteLoop:
    """
    Plan-and-Execute 策略——"先生成计划，再逐步执行和修订"（§7.6）。

    适合多步骤、依赖明确的任务（比如"重构认证模块"需要先研究、再改、
    再测试）。与 ReAct 的关键区别：它在 Decide 之前多了一个
    Contextualize 阶段的"规划"产物——`plan`，后续每轮都对照计划
    判断是否偏离、是否需要修订。

    计划存在 `state.metadata["plan"]`，是任务列表，每项含状态：
        {"step": "读取配置文件", "status": "pending", "result": None}
    """

    # 策略注册名，对应 Profile 中的 `strategy="plan_execute"`
    name = "plan_execute"

    def __init__(self, max_steps: int = 12, max_revisions: int = 2) -> None:
        # 多步骤任务通常链路更长，默认步数上限比 ReAct 更宽裕（12 步）
        self.max_steps = max_steps
        # 允许修订计划的最大次数上限（防止反复推翻计划导致死循环）
        self.max_revisions = max_revisions

    async def initialize(self, request: Any) -> LoopState:
        """初始化规划型状态：预置空的 `plan` 与 `revision_count` 槽位。"""
        state = LoopState()
        # 从最前端 PERCEIVE 阶段起步，先完整理解任务目标
        state.phase = LoopPhase.PERCEIVE
        # 提取任务目标写入元数据
        state.metadata["objective"] = getattr(request, "objective", "")
        # 初始化空计划列表；计划由外层在规划轮次中让模型首次填充
        state.metadata["plan"] = []  # 计划由模型在 Decide 阶段首次填充
        # 初始化计划修订次数计数器
        state.metadata["revision_count"] = 0
        return state

    async def next(self, state: LoopState) -> LoopTransition:
        """推进一轮 Plan-and-Execute 状态转移：先确保有计划，再围绕未完成步骤推进执行。"""
        # ── 1. 步数保护 ────────────────────────────────────────────
        if state.step_count >= self.max_steps:
            state.phase = LoopPhase.STOP_CONTINUE
            state.termination_reason = "max_steps_exceeded"
            return LoopTransition(
                transfer=FAILED,
                state=state,
                reason="max_steps_exceeded",
                event=LoopEvent(LoopPhase.STOP_CONTINUE, {"reason": "max_steps_exceeded"}),
            )

        # ── 2. 已有最终回答 → 完成 ──────────────────────────────────
        if state.has_final_answer:
            state.phase = LoopPhase.STOP_CONTINUE
            state.termination_reason = "final_answer"
            return LoopTransition(
                transfer=COMPLETE,
                state=state,
                event=LoopEvent(LoopPhase.STOP_CONTINUE, {"reason": "final_answer"}),
            )

        # ── 3. 计划检查（与 ReAct 的核心分水岭）──────────────────────
        # 从元数据取出当前步骤计划列表
        plan = state.metadata.get("plan", [])
        # 计划为空 → 先进入 CONTEXTUALIZE（附带 planning=True 信号），让 Harness 驱动模型生成计划
        if not plan:
            state.phase = LoopPhase.CONTEXTUALIZE
            return LoopTransition(
                transfer=CONTINUE,
                state=state,
                event=LoopEvent(LoopPhase.CONTEXTUALIZE, {"planning": True}),
            )

        # 统计计划中尚未标记为 "done" 的剩余步骤，用于事件追踪进度
        # 计划还有未完成步骤，且当前无待执行工具 → 请求 Decider 继续
        pending = [s for s in plan if s.get("status") != "done"]

        # ── 4. 有待执行工具 → 进入 Act ──────────────────────────────
        if state.pending_tool_calls:
            state.phase = LoopPhase.ACT
            state.step_count += 1  # 记录一步实际行动
            return LoopTransition(
                transfer=CONTINUE,
                state=state,
                # 在事件载荷中透出 remaining_steps，方便前端进度条或日志追踪计划推进情况
                event=LoopEvent(LoopPhase.ACT, {"remaining_steps": len(pending)}),
            )

        # ── 5. 需要人工审批 → 暂停 ──────────────────────────────────
        if state.requires_approval:
            return LoopTransition(
                transfer=WAIT_APPROVAL,
                state=state,
                event=LoopEvent(LoopPhase.ACT, {"requires_approval": True}),
            )

        # ── 6. 计划未完成且当前无待调工具 → 回到 Decide 决定下一个计划步骤的行动 ──
        state.phase = LoopPhase.DECIDE
        return LoopTransition(
            transfer=CONTINUE,
            state=state,
            event=LoopEvent(LoopPhase.DECIDE, {"remaining_steps": len(pending)}),
        )

    async def resume(self, checkpoint: Any, event: Any) -> LoopState:
        """从 Checkpoint 恢复状态：除了消息和步数，还必须恢复存有 plan 的 metadata。"""
        state = LoopState()
        if isinstance(checkpoint, dict):
            # 恢复 metadata（包含已生成的 plan 与 revision_count），避免恢复后重复从头规划
            state.metadata = checkpoint.get("metadata", {})
            state.step_count = checkpoint.get("step_count", 0)
            state.messages = checkpoint.get("messages", [])
            state.has_final_answer = checkpoint.get("has_final_answer", False)
        return state

    async def cancel(self, state: LoopState, reason: str) -> None:
        """取消当前计划执行，写入终止原因并置为 STOP_CONTINUE。"""
        state.termination_reason = reason
        state.phase = LoopPhase.STOP_CONTINUE


class ReflectVerifyLoop:
    """
    Reflect-and-Verify 策略——"执行结果经过独立验证或反思"（§7.6）。

    适合高正确性任务（代码生成、安全修复）。关键差异：在 Observe 之后、
    Stop/Continue 之前，强制插入一个 **Verify** 阶段，把执行结果交给
    独立的 Result Verifier 校验。只有验证通过才 COMPLETE，否则回到
    Decide 修订（Revise）。

    与 ReAct 的"模型自己觉得对就结束"不同，这里引入"外部裁判"。
    """

    # 策略注册名，对应 Profile 中的 `strategy="reflect_verify"`（如 REVIEW_AGENT）
    name = "reflect_verify"

    def __init__(self, max_steps: int = 10, max_revisions: int = 3) -> None:
        # 总行动步数上限，默认 10 步
        self.max_steps = max_steps
        # 允许验证失败后重新反思修订的最大次数，默认 3 次
        self.max_revisions = max_revisions

    async def initialize(self, request: Any) -> LoopState:
        """初始化带验证状态机的 LoopState：显式将 `verified` 置为 False。"""
        state = LoopState()
        state.phase = LoopPhase.PERCEIVE
        state.metadata["objective"] = getattr(request, "objective", "")
        # 记录已发生的反思修订轮次
        state.metadata["revision_count"] = 0
        # 外部验证器是否已放行的布尔门禁，默认必须为 False（未经核验不得完成）
        state.metadata["verified"] = False
        return state

    async def next(self, state: LoopState) -> LoopTransition:
        """推进一轮 Reflect-and-Verify 状态转移：核心是在 COMPLETE 前加一道 VERIFY 硬门禁。"""
        # ── 1. 步数保护 ────────────────────────────────────────────
        if state.step_count >= self.max_steps:
            state.phase = LoopPhase.STOP_CONTINUE
            state.termination_reason = "max_steps_exceeded"
            return LoopTransition(
                transfer=FAILED,
                state=state,
                reason="max_steps_exceeded",
                event=LoopEvent(LoopPhase.STOP_CONTINUE, {"reason": "max_steps_exceeded"}),
            )

        # ── 2. 强校验门禁：有最终回答，但尚未通过独立验证 → 拦截进入 VERIFY ──
        # 有最终回答，但必须先 Verify（这是本策略的核心约束）
        if state.has_final_answer and not state.metadata.get("verified"):
            state.phase = LoopPhase.VERIFY  # 指示 Harness 调用独立 Result Verifier 检查答案质量
            return LoopTransition(
                transfer=CONTINUE,  # 不结束循环，而是继续执行 VERIFY 阶段
                state=state,
                event=LoopEvent(
                    LoopPhase.VERIFY, {"revision_count": state.metadata["revision_count"]}
                ),
            )

        # ── 3. 双条件同时满足（有最终回答 AND 已验证通过）→ 放行完成 ──
        if state.has_final_answer and state.metadata.get("verified"):
            state.phase = LoopPhase.STOP_CONTINUE
            # 使用区分度更高的终止原因 "final_answer_verified"，便于评测统计验证通过率
            state.termination_reason = "final_answer_verified"
            return LoopTransition(
                transfer=COMPLETE,
                state=state,
                event=LoopEvent(LoopPhase.STOP_CONTINUE, {"reason": "final_answer_verified"}),
            )

        # ── 4. 有待执行工具 → 进入 Act ──────────────────────────────
        if state.pending_tool_calls:
            state.phase = LoopPhase.ACT
            state.step_count += 1
            return LoopTransition(
                transfer=CONTINUE,
                state=state,
                event=LoopEvent(LoopPhase.ACT, {}),
            )

        # ── 5. 需要人工审批 → 暂停 ──────────────────────────────────
        if state.requires_approval:
            return LoopTransition(
                transfer=WAIT_APPROVAL,
                state=state,
                event=LoopEvent(LoopPhase.ACT, {"requires_approval": True}),
            )

        # ── 6. 否则进入 Decide（首次思考或验证不通过后的反思修订）──
        state.phase = LoopPhase.DECIDE
        return LoopTransition(transfer=CONTINUE, state=state, event=LoopEvent(LoopPhase.DECIDE, {}))

    async def resume(self, checkpoint: Any, event: Any) -> LoopState:
        """从 Checkpoint 恢复状态，保留 metadata 中的 verified 与 revision_count 标记。"""
        state = LoopState()
        if isinstance(checkpoint, dict):
            state.metadata = checkpoint.get("metadata", {})
            state.step_count = checkpoint.get("step_count", 0)
            state.messages = checkpoint.get("messages", [])
            state.has_final_answer = checkpoint.get("has_final_answer", False)
        return state

    async def cancel(self, state: LoopState, reason: str) -> None:
        """取消当前验证型循环。"""
        state.termination_reason = reason
        state.phase = LoopPhase.STOP_CONTINUE


class DirectToolLoop:
    """
    Direct-Tool 策略——"已知工具和参数的简单任务，减少模型轮次"（§7.6）。

    适合"翻译这一段文字""列出文件""运行某个已知测试"这类确定性任务。
    它跳过模型反复 Decide，直接把请求映射为一次工具调用，执行后立即
    完成，大幅降低 Token 和延迟。

    注意：这是**受信任的确定性路径**，仅当 Harness 已确认目标工具
    和参数合法时才使用（安全策略仍然生效，只是少了模型探索）。
    """

    # 策略注册名，对应 Profile 中的 `strategy="direct_tool"`
    name = "direct_tool"

    def __init__(
        self, tool_name: str | None = None, arguments: dict[str, Any] | None = None
    ) -> None:
        # 可在构造策略时静态绑定要直接调用的工具名；也可留空待 initialize 时从 request 动态读取
        self.tool_name = tool_name
        # 静态绑定的工具参数；使用 `arguments or {}` 避免默认值为 None 导致后续解包报错
        self.arguments = arguments or {}

    async def initialize(self, request: Any) -> LoopState:
        """跳过 Perceive/Contextualize/Decide，直接把目标工具装入 `pending_tool_calls` 准备执行。"""
        state = LoopState()
        # 起始阶段直接定位于 ACT
        state.phase = LoopPhase.ACT
        # 优先使用构造参数，其次从 request 里取直接工具调用（若构造时未指定）
        name = self.tool_name or getattr(request, "direct_tool", None)
        args = self.arguments or getattr(request, "direct_tool_args", {})
        if name:
            # 构造一个最小工具调用对象（用 dict 表示，外层 Harness 负责按权限校验并执行）
            state.pending_tool_calls = [{"name": name, "arguments": args}]
        # 保留目标描述供日志记录
        state.metadata["objective"] = getattr(request, "objective", "")
        return state

    async def next(self, state: LoopState) -> LoopTransition:
        """极简两拍状态机：第 1 拍直调工具，第 2 拍直接收尾完成。"""
        # 如果外层已经提前填好了最终答案，直接完成退出
        if state.has_final_answer:
            state.phase = LoopPhase.STOP_CONTINUE
            state.termination_reason = "final_answer"
            return LoopTransition(transfer=COMPLETE, state=state)

        # 第 1 拍（首次）：直接执行待执行工具（完全不经过模型 Decide，节省一次 LLM 往返）
        if state.pending_tool_calls and state.step_count == 0:
            state.phase = LoopPhase.ACT
            state.step_count += 1  # 递增为 1，确保工具只会被直接触发这一次
            return LoopTransition(
                transfer=CONTINUE,
                state=state,
                # 事件中标记 direct=True，方便监控区分“直调快路径”与“模型驱动调用”
                event=LoopEvent(LoopPhase.ACT, {"direct": True}),
            )

        # 第 2 拍：工具已执行但还没有最终回答 → 标记完成（Harness 会把工具结果
        # 当作最终回答提交）。这是一种"一步到位"的短路径。
        state.phase = LoopPhase.STOP_CONTINUE
        state.termination_reason = "direct_tool_done"
        state.has_final_answer = True  # 置位完成标志，通知外层输出工具结果
        return LoopTransition(transfer=COMPLETE, state=state)

    async def resume(self, checkpoint: Any, event: Any) -> LoopState:
        """DirectToolLoop 是一步短路径，无复杂多轮上下文，恢复直接返回空白初始状态。"""
        return LoopState()

    async def cancel(self, state: LoopState, reason: str) -> None:
        """记录取消原因。"""
        state.termination_reason = reason


class GraphNodeLoop:
    """
    Graph-Node 策略——"由 AgentGraph 调度的子任务，受节点输入、输出
    和预算约束"（§7.6）。

    当一个 Agent 作为 AgentGraph 的一个节点运行时，它的输入来自上游
    节点、输出需要符合节点定义的 schema、预算受图级分配约束。这个策略
    把这些"图约束"固化进 Loop 状态，使 Agent 在节点内仍能走七阶段，
    但边界（输入 schema / 输出 schema / 预算）由 Graph Runtime 控制。
    """

    # 策略注册名，对应 Profile 或图节点配置中的 `strategy="graph_node"`
    name = "graph_node"

    def __init__(
        self,
        input_schema: dict[str, Any] | None = None,
        output_schema: dict[str, Any] | None = None,
    ) -> None:
        # 上游图节点流入数据的结构契约（JSON Schema 等），缺省为空字典
        self.input_schema = input_schema or {}
        # 本节点输出给下游节点的数据结构契约，缺省为空字典
        self.output_schema = output_schema or {}

    async def initialize(self, request: Any) -> LoopState:
        """把图级契约（输入/输出 schema 与节点预算）注入 `LoopState.metadata`。"""
        state = LoopState()
        state.phase = LoopPhase.PERCEIVE
        state.metadata["objective"] = getattr(request, "objective", "")
        # 固化节点输入契约，供 Harness / Middleware 校验上游入参
        state.metadata["input_schema"] = self.input_schema
        # 固化节点输出契约，供模型结构化输出约束与下游对接校验
        state.metadata["output_schema"] = self.output_schema
        # 挂载由 Graph Runtime 分配的节点级预算视图（如 {"exhausted": False, ...}）
        state.metadata["node_budget"] = getattr(request, "budget", {})
        return state

    async def next(self, state: LoopState) -> LoopTransition:
        """推进一轮图节点子任务：优先响应图级预算熔断，其次走标准 Agent 决策执行流。"""
        # ── 1. 图级预算熔断检查（取代固定 max_steps，服从 Graph Runtime 的全局预算管控）──
        budget = state.metadata.get("node_budget", {})
        if budget.get("exhausted"):
            state.phase = LoopPhase.STOP_CONTINUE
            state.termination_reason = "node_budget_exhausted"
            return LoopTransition(
                transfer=FAILED,  # 通知 Graph Runtime 该节点因预算耗尽失败，可触发图级补偿或终止
                state=state,
                reason="node_budget_exhausted",
                event=LoopEvent(LoopPhase.STOP_CONTINUE, {"reason": "node_budget_exhausted"}),
            )

        # ── 2. 已有最终回答 → 节点执行完成 ──────────────────────────
        if state.has_final_answer:
            state.phase = LoopPhase.STOP_CONTINUE
            state.termination_reason = "final_answer"
            return LoopTransition(
                transfer=COMPLETE,
                state=state,
                event=LoopEvent(LoopPhase.STOP_CONTINUE, {"reason": "final_answer"}),
            )

        # ── 3. 有待执行工具 → 进入 Act ──────────────────────────────
        if state.pending_tool_calls:
            state.phase = LoopPhase.ACT
            state.step_count += 1
            return LoopTransition(
                transfer=CONTINUE, state=state, event=LoopEvent(LoopPhase.ACT, {})
            )

        # ── 4. 需要人工审批 → 暂停节点等待审批 ──────────────────────
        if state.requires_approval:
            return LoopTransition(
                transfer=WAIT_APPROVAL,
                state=state,
                event=LoopEvent(LoopPhase.ACT, {"requires_approval": True}),
            )

        # ── 5. 默认进入 Decide 让模型结合节点输入与输出 schema 做决策 ──
        state.phase = LoopPhase.DECIDE
        return LoopTransition(transfer=CONTINUE, state=state, event=LoopEvent(LoopPhase.DECIDE, {}))

    async def resume(self, checkpoint: Any, event: Any) -> LoopState:
        """从 Checkpoint 恢复图节点状态，保留 metadata 中的 schema 与 node_budget 约束。"""
        state = LoopState()
        if isinstance(checkpoint, dict):
            state.metadata = checkpoint.get("metadata", {})
            state.step_count = checkpoint.get("step_count", 0)
            state.messages = checkpoint.get("messages", [])
            state.has_final_answer = checkpoint.get("has_final_answer", False)
        return state

    async def cancel(self, state: LoopState, reason: str) -> None:
        """响应图级取消或超时中断，写入终止原因并置为 STOP_CONTINUE。"""
        state.termination_reason = reason
        state.phase = LoopPhase.STOP_CONTINUE


# ═════════════════════════════════════════════════════════════════
# 策略注册表
# ═════════════════════════════════════════════════════════════════


class LoopStrategyRegistry:
    """
    按名字查找 Loop 策略的注册表。

    Agent Profile 通过 `strategy: react` 字段显式选择策略（§7.6）。
    注册表把字符串映射到策略类，让 Profile 与实现解耦。

    设计模式：注册表模式（Registry Pattern）+ 简单工厂（Factory Method `create`），
    彻底消除外层根据策略名写一长串 `if/elif` 的硬编码分支，符合开闭原则（OCP）。
    """

    def __init__(self) -> None:
        # 内部策略映射表：以各策略类的 `.name` 常量为键、类本身为值，避免手工重复拼写字符串出错
        self._strategies: dict[str, type] = {
            ReactLoop.name: ReactLoop,
            PlanExecuteLoop.name: PlanExecuteLoop,
            ReflectVerifyLoop.name: ReflectVerifyLoop,
            DirectToolLoop.name: DirectToolLoop,
            GraphNodeLoop.name: GraphNodeLoop,
        }

    def get(self, name: str) -> type | None:
        """按名字取策略类；未知名字返回 None（安全降级，不抛 KeyError）。"""
        return self._strategies.get(name)

    def create(self, name: str, **kwargs: Any) -> AgentLoop | None:
        """按名字实例化策略；未知名字返回 None，存在则透传 `**kwargs` 给对应策略构造函数。"""
        # 先查表获取策略类
        cls = self._strategies.get(name)
        # 查到则带参实例化返回，未注册则返回 None 交由调用方处理或回退默认策略
        return cls(**kwargs) if cls else None

    def names(self) -> list[str]:
        """返回所有已注册的策略名称列表，便于配置校验、CLI 帮助展示或报错提示。"""
        return list(self._strategies.keys())


# 默认注册表（模块级单例，供 Profile 解析时查询）
DEFAULT_REGISTRY = LoopStrategyRegistry()
