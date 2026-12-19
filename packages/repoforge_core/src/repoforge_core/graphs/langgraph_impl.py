"""
LangGraph 可执行工作流 ─────────────────────────────────────────

本模块定义 RepoForge 真正会跑的 Agent 工作流。

两个 Graph：

1. `software_change_graph` —— Bug 修复 / 小功能开发（13 个注册节点，支持复杂度路由与多文件并行编码）
   START → 验证输入 → 检索上下文 → 复杂度路由器（complexity_router，零 LLM 分流）
         ├─ [Fast Path：明确单文件局部改动] → fast_plan（确定性单文件计划，跳过 2 轮 LLM）──┐
         └─ [Full Path：中大型/跨模块改动]  → 研究（research_agent）→ 计划（plan_agent）───┤
                                                                                            ▼
         → 计划校验（plan_verifier）→ 人工审批（approval_gate / interrupt）
         → 编码（coding_agent：单文件直改 / 多文件自动触发 Coordinator + ParallelDAGExecutor 受控并行 DAG）
         → 测试（test_agent）→ 审查（review_agent）→ 结果验证（result_verifier）→ 结束（finalize）
   其中"测试失败/审查不过"会回到编码（或触发有限次动态 Re-plan），最多重试 N 次。

2. `code_question_graph` —— 代码问答
   START → 验证 → 检索 → 回答 → 结束

关键机制（初学者最容易困惑的三点）：

**① 状态（State）**
每个节点都接收同一个 dict（State），返回"要更新的字段"。
不要返回完整 state，LangGraph 会自动合并。

**② 依赖注入（GraphServices）**
节点函数不直接 new 模型、不直接连数据库，
所有外部能力都从 `services` 拿。这样：
- 测试时可以注入 Fake 模型和假工具；
- Worker 里注入真实模型和真实工作区；
- 节点本身是纯逻辑，好读好改。

**③ 人工审批（interrupt / Command）**
审批门节点调用 `interrupt(payload)` 会把整个图"冻住"并写 checkpoint。
用户批准后，Worker 用 `Command(resume={"approved": True})` 恢复，
节点从头重跑一次，但这次 `interrupt()` 直接返回 resume 值，不再暂停。
"""

# 启用延迟求值类型注解（PEP 563），允许在类型签名中前向引用尚未声明的类型
from __future__ import annotations

# 标准库 json：用于解析 LLM 输出的 JSON、以及序列化计划/研究结论/失败分析嵌入 Prompt
import json
# 标准库 dataclass/field：定义依赖注入容器 GraphServices，field(default_factory=...) 避免可变默认参数陷阱
from dataclasses import dataclass, field
# 标准库 Path：表示隔离工作区仓库根目录，用于确定性路径校验和规则文件加载
from pathlib import Path
# 类型标注工具：Literal 严格约束路由返回值集合，Protocol 定义鸭子类型接口，TypedDict 定义 LangGraph 状态 Schema
from typing import Any, Literal, Protocol, TypedDict
# 标准库 UUID/uuid4：强类型标识 run_id、repository_id 与单次节点执行 node_execution_id
from uuid import UUID, uuid4

# 导入 LangGraph 核心原语：START/END 虚拟起止节点、StateGraph 状态图构建器
from langgraph.graph import END, START, StateGraph
# 导入 LangGraph 动态控制原语：Command 支持节点内同时更新状态并跳转，interrupt 支持人机协同暂停并落库 checkpoint
from langgraph.types import Command, interrupt

# 导入底层 Agent 执行底座（ReAct 循环引擎）、请求对象和可观测事件对象
from repoforge_core.agents.harness import (
    AgentHarness,
    AgentRequest,
    HarnessEvent,
)
# 导入对话模型抽象协议（屏蔽 OpenAI/DeepSeek/FakeModel 差异）
from repoforge_core.agents.model_provider import ChatModel
# 导入预定义的 Agent 角色配置字典（researcher/planner/coder/reviewer/tester）及档案类型
from repoforge_core.agents.profiles import AGENT_PROFILES, AgentProfile
# 导入结果终审验证器（四层检查：确定性/策略/证据/语义）
from repoforge_core.agents.verifier import ResultVerifier
# 导入安全策略工厂：审批前默认只读策略 default_policy，审批后允许沙箱内写入/测试的策略 sandboxed_after_approval
from repoforge_core.tools.policy import default_policy, sandboxed_after_approval
# 导入工具注册表（维护所有工具的 JSON Schema 定义，供 LLM Function Calling 使用）
from repoforge_core.tools.registry import ToolRegistry

# ═════════════════════════════════════════════════════════════════
# 依赖注入容器
# ═════════════════════════════════════════════════════════════════


# 结构化子类型（Protocol）：只要实现了异步 __call__(event) 方法的对象（如 RunEventPublisher.emit），都满足该协议
class Emitter(Protocol):
    """事件发射器：把节点进展写进数据库/推给前端。"""

    # 异步可调用签名：接收一条 HarnessEvent 并将其写入持久层或推送给前端 SSE
    async def __call__(self, event: HarnessEvent) -> None: ...


# 结构化子类型（Protocol）：工具执行器的抽象接口，解耦图节点与底层沙箱文件/命令执行实现
class ToolExecutorProtocol(Protocol):
    """工具执行器：真正去读文件、跑测试。"""

    # 异步可调用签名：按工具名和参数字典执行工具，返回统一通信格式 {"ok": bool, "data": ..., "error": ...}
    async def __call__(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


# 依赖注入容器（Dependency Injection Container）：集中封装图运行所需的所有外部服务与可调参数
@dataclass
class GraphServices:
    """
    Graph 运行所需的全部外部能力。

    参数:
        model:         对话模型（Fake 或真实 LLM）
        tool_executor: 工具执行器（绑定到隔离工作区）
        emit:          事件发射器（写 run_events + Redis 推送）
        retrieval:     检索引擎（可为 None，退化为不检索）
        memory:        记忆检索器（可为 None，退化为不使用长期记忆）
        memory_promoter: 记忆晋升器（可为 None，退化为不写入长期记忆）
        repository_id: 当前仓库 ID（检索时用）
        repo_root:     当前任务隔离工作区根目录（用于 L2 规则加载、复杂度路由文件核验与计划物理校验）
        require_approval:
                       True  → 计划必须人工批准（生产默认）
                       False → 自动批准（本地演示 / 自动化测试）
        max_repair_cycles: 测试/审查失败后最多回到编码几次
        test_profile:  跑测试用的命令档案名
        mcp_tool_names: 已通过 MCPToolBridge 动态挂载的外部 MCP 工具名元组
        enable_fast_path: 是否开启零 LLM 复杂度路由器（单文件局部改动走 Fast Path）
        enable_parallel_multiagent: 是否在已批准计划含 >=2 个独立文件时启用 ParallelDAGExecutor 并行编码
        multiagent_root_budget: 并行编码阶段根预算上限（供 BudgetLedger 切分子任务预留）
        multiagent_synthesis_reserve: 为并行执行后审查与汇总锁定的保底预留预算
    """

    # 必填：底层对话大语言模型实例（生产环境为真实 LLM，单测可替换为 FakeModel）
    model: ChatModel
    # 必填：绑定了隔离工作区沙箱的工具执行函数
    tool_executor: ToolExecutorProtocol
    # 必填：事件发射器（写入 run_events 表并推送 Redis Pub/Sub）
    emit: Emitter
    # 可选：四路混合检索引擎（FTS + 向量 + 符号 + AST Code GraphRAG + 重排），为 None 时跳过预检索
    retrieval: Any = None
    # 可选：L4 跨任务长期记忆检索服务，为 None 时不使用历史经验
    memory: Any = None
    # 可选：L4 长期记忆晋升写入服务，为 None 时任务完成后不沉淀记忆
    memory_promoter: Any = None
    # 当前仓库 UUID 字符串，用于检索和记忆查询的仓库级范围过滤
    repository_id: str = ""
    # 当前任务隔离工作区根目录路径，用于加载 L2 声明式规则及 plan_verifier 物理文件核验
    repo_root: str = ""
    # 人工审批开关：True 时在 approval_gate 调用 interrupt() 暂停等待人工确认；False 时自动放行
    require_approval: bool = True
    # 自动修复循环（Repair Loop）最大重试轮数配置项
    max_repair_cycles: int = 2
    # workspace.run_tests 工具使用的预设测试命令档案名（如 "pytest" / "npm_test"）
    test_profile: str = "pytest"
    # 工具注册表实例：使用 default_factory 确保每个 GraphServices 获得独立实例，互不污染
    tool_registry: ToolRegistry = field(default_factory=ToolRegistry)
    # 当前 Run 通过 MCPToolBridge 动态发现并绑定的外部 MCP 工具名列表（如 ("mcp.repo.read_file", ...)）
    # 所有 MCP 工具均经 PolicyEngine 按信任级别与风险等级统一裁决，并在调用期受 CAPABILITY_DRIFT 保护
    mcp_tool_names: tuple[str, ...] = ()
    # 任务复杂度路由器开关：True 时单文件明确改动自动走 Fast Path（跳过研究与规划两轮 LLM）
    enable_fast_path: bool = True
    # 多文件并行 Multi-Agent DAG 开关：True 时已批准计划含 >=2 个独立文件自动调用 Coordinator + ParallelDAGExecutor 并发修改
    enable_parallel_multiagent: bool = True
    # 多智能体并行编码阶段的根预算上限（供 BudgetLedger 切分子任务预留）
    multiagent_root_budget: int = 120_000
    # 为并行执行后的审查/汇总阶段锁定的保底预留预算（防子任务把额度耗光导致无法收尾）
    multiagent_synthesis_reserve: int = 15_000


# ═════════════════════════════════════════════════════════════════
# 状态定义
# ═════════════════════════════════════════════════════════════════


# LangGraph 全局共享状态 Schema（total=False 表示各字段均为可选，每个节点只需返回增量更新的局部 dict）
class SoftwareChangeState(TypedDict, total=False):
    """
    软件变更工作流的状态。

    原则：**状态里只放小数据和引用**，不放代码全文、不放测试日志全文。
    大内容（diff、日志）截断后存放，或写 Artifact 只保留 ID。
    """

    # 基础上下文元数据（启动图时由调用方传入）
    run_id: str  # 当前 Run 的唯一 UUID 字符串（也用作 LangGraph checkpoint 的 thread_id）
    task_id: str  # 关联的上层业务 Task ID
    repository_id: str  # 目标仓库 UUID 字符串
    objective: str  # 用户输入的自然语言任务目标（如“修复某个 Bug”）
    task_type: str  # 任务类型标识（如 bugfix / feature / refactor）

    # 检索与分层记忆（由 retrieve_context 节点填充，供后续所有 Agent 节点共享消费）
    context_hits: list[dict[str, Any]]  # 代码检索引擎召回的相关代码片段摘要列表
    context_trace: dict[str, int]  # 检索各路召回耗时与命中数追踪指标（用于可观测性）
    # L2 声明式仓库硬规则（REPOFORGE.md / AGENTS.md / CLAUDE.md + .repoforge/rules/*.md）
    repo_rules: list[dict[str, Any]]
    # L4 跨任务长期记忆（跨 Run 复用的经验：历史踩坑、项目约定、用户偏好）
    memory_hits: list[dict[str, Any]]

    # 复杂度路由与多智能体并行编排状态
    routing_mode: str  # 可选外部强制模式："auto"（默认自动路由）| "fast" | "full"
    execution_path: str  # 路由器实际选中的执行路径："fast"（轻量单文件直出）| "full"（完整 11 节点）
    routing_reason: str  # 路由决策的可读理由（写入事件流与 Trace 便于审计）
    fast_target_files: list[str]  # Fast Path 锁定的明确单文件目标路径列表
    multiagent_summary: dict[str, Any]  # 多文件并行 DAG 执行后的 CoordinationResult 摘要（波次、完成列表、预算账单）

    # 各阶段结果（调研 -> 规划 -> 确定性计划校验）
    research_result: dict[str, Any]  # research_agent 产出的根因定位、关键文件与符号分析 JSON
    implementation_plan: dict[str, Any]  # plan_agent 产出的结构化改动计划（summary / changes / test_commands）
    plan_valid: bool  # plan_verifier 确定性规则校验是否通过
    plan_validation_errors: list[str]  # 计划校验失败时的具体错误列表（回注给 plan_agent 做 Reflexion 修正）
    plan_attempt: int  # 已尝试生成计划的次数（用于 >=3 次熔断，防止规划死循环）
    replan_count: int  # 已触发动态重规划（Dynamic Re-plan）的次数（硬上限 1 次，防无限振荡）

    # 审批阶段状态（由 approval_gate 写入）
    plan_approved: bool  # 人工（或自动模式）是否批准了当前计划
    approval_decision: dict[str, Any]  # 完整的审批决策载荷（含 approved、reason 等字段）

    # 执行阶段产物（编码 -> 测试 -> 审查）
    code_changes: dict[str, Any]  # coding_agent 执行后的 git 事实摘要（files_modified、diff 截断、总结）
    test_result: dict[str, Any]  # test_agent 跑出的客观测试结果（passed、exit_code、日志尾部、失败分析）
    review_result: dict[str, Any]  # review_agent 产出的审查结论（approved、concerns 清单、摘要）

    # 验证阶段状态（由 result_verifier 写入）
    verification_passed: bool  # 四层终审验证器是否给出 pass 裁决
    verification_report: dict[str, Any]  # 完整验证报告（verdict、confidence、checks 明细、修复指令）

    # 控制与收尾字段
    error_message: str  # 失败时面向前端展示的可读失败原因
    status: str  # 当前图状态（running / completed / failed）
    repair_count: int  # 累计进入 coding_agent 的轮次计数（第 1 轮为初次编码，后续为 Repair Loop 修复轮次）
    events: list[dict[str, Any]]  # 预留事件列表字段


# 代码问答工作流的状态 Schema（仅含只读检索与引用回答所需字段，无修改/审批/修复循环状态）
class CodeQuestionState(TypedDict, total=False):
    """代码问答工作流的状态（比变更流程简单得多）。"""

    run_id: str  # 当前 Run ID
    repository_id: str  # 目标仓库 ID
    objective: str  # 用户提出的代码问题
    context_hits: list[dict[str, Any]]  # 检索召回的代码片段列表
    repo_rules: list[dict[str, Any]]  # L2 仓库声明式规则列表
    answer: str  # qa_agent 生成的最终回答文本
    citations: list[dict[str, Any]]  # 提取的“文件+行号”引用清单，方便前端点击跳转源码
    status: str  # 最终状态（running / completed / failed）
    error_message: str  # 校验失败或异常时的错误提示


# ═════════════════════════════════════════════════════════════════
# 通用辅助
# ═════════════════════════════════════════════════════════════════
# ═════════════════════════════════════════════════════════════════
# 1. 基础底座辅助函数（可观测性与配置获取）
# ═════════════════════════════════════════════════════════════════


# 异步辅助函数：安全地发送工作流事件，接收依赖容器 services、事件类型字符串和载荷字典，无返回值
async def _emit(services: GraphServices, event_type: str, payload: dict[str, Any]) -> None:
    """安全地发事件（发射器出错不应该影响主流程）。"""
    # 防御性检查：如果未配置事件发射器，直接跳过
    if services.emit is None:
        return
    try:
        # 构造 HarnessEvent 事件对象，并异步调用发射器（写库或推 Redis）
        await services.emit(HarnessEvent(event_type=event_type, payload=payload))
    # 捕获所有异常（noqa: BLE001 用于告诉 Linter 忽略“捕获宽泛异常”的警告）
    except Exception:  # noqa: BLE001 - 观测失败不能拖垮业务
        # 静默吞掉异常：监控/日志系统的故障绝不能导致核心业务流程中断
        return


# 同步辅助函数：根据键名获取预定义的 Agent 角色配置（如工具权限、系统提示词等）
def _profile(key: str) -> AgentProfile:
    """取 Agent 档案（拼错 key 时立刻报错，而不是静默降级）。"""
    try:
        # 从全局配置字典 AGENT_PROFILES 中查找对应的配置
        return AGENT_PROFILES[key]
    except KeyError as exc:
        # 快速失败（Fail-Fast）：如果是代码里把角色名拼错了，属于开发期 Bug，
        # 使用 raise ... from exc 保留原始异常栈并抛出明确的 ValueError
        raise ValueError(f"未知的 Agent Profile: {key}") from exc


# ═════════════════════════════════════════════════════════════════
# 2. 长期记忆生命周期管理（检索 -> 格式化注入 -> 经验沉淀）
# ═════════════════════════════════════════════════════════════════


# 异步函数：在任务开始阶段检索相关的历史长期记忆，默认最多取前 5 条（top_k=5）
async def _retrieve_memories(
    services: GraphServices, state: SoftwareChangeState, top_k: int = 5
) -> list[dict[str, Any]]:
    """检索与当前任务相关的长期记忆。（文档字符串略）"""
    # 如果未注入记忆组件（退化模式），直接返回空列表
    if services.memory is None:
        return []

    # 从状态中安全获取用户目标 objective，若为 None 则转为空串并去除首尾空白
    objective = (state.get("objective") or "").strip()
    # 如果目标为空，无法进行语义检索，直接返回空列表
    if not objective:
        return []

    try:
        # 延迟导入（Lazy Import）：仅在实际启用记忆功能时才加载相关模块，减少顶层依赖与循环引用风险
        from repoforge_core.memory.models import MemoryQuery
        from repoforge_core.shared.infrastructure.orm_base import LOCAL_OWNER_ID

        # 构建记忆检索请求对象
        query = MemoryQuery(
            owner_id=LOCAL_OWNER_ID,  # 绑定当前租户/用户 ID
            # 如果配置了仓库 ID，则转为 UUID 对象做库级过滤；否则为 None（全局检索）
            repository_id=UUID(services.repository_id) if services.repository_id else None,
            text=objective,  # 用任务目标作为检索查询词
            top_k=top_k,  # 限制返回条数
        )
        # 异步调用记忆引擎执行检索
        result = await services.memory.search(query)
    except Exception:  # noqa: BLE001 - 记忆检索失败不影响主流程
        # 优雅降级：向量库或数据库连接失败时静默返回空列表，保证主干流程继续运行
        return []

    # 列表推导式：将底层领域对象（ORM/Pydantic 模型）裁剪、脱敏为轻量的基础字典列表存入 State
    return [
        {
            "id": str(item.memory.id),  # UUID 转字符串，方便 JSON 序列化
            "type": str(item.memory.memory_type),  # 记忆类型（如情景记忆、规则记忆）
            "title": item.memory.title,  # 记忆标题
            "content": item.memory.content[
                :500
            ],  # 截断正文至最多 500 字符，遵守“State 不放长文本”原则
            "score": item.score,  # 相似度得分
            "route": item.retrieval_route,  # 召回通道标识（如向量召回、关键词召回）
        }
        for item in result.memories
    ]


# 同步函数：将 State 中的 L4 长期记忆转换为带分数与来源的不可信 ContextChunk 元组（供 ContextEngine 分层裁剪与防注入隔离）
def _memory_chunks(state: Any, limit: int = 5) -> tuple[Any, ...]:
    """将 State 中的 `memory_hits` 转为 `ContextChunk(layer=MEMORY, trusted=False)` 列表。"""
    hits = state.get("memory_hits") or []
    if not hits:
        return ()
    from repoforge_core.contexts import ContextChunk, ContextLayer

    return tuple(
        ContextChunk(
            layer=ContextLayer.MEMORY,
            text=f"[{hit.get('type')}] {hit.get('title')}: {str(hit.get('content', ''))[:300]}",
            trusted=False,
            score=float(hit.get("score") or 0.0),
            source=f"memory:{hit.get('id') or hit.get('route') or 'l4'}",
        )
        for hit in hits[:limit]
    )


# 同步函数：将 State 中的代码检索命中转换为带分数、文件路径与起止行号的不可信 ContextChunk 元组
def _knowledge_chunks(state: Any, limit: int = 8) -> tuple[Any, ...]:
    """将 State 中的 `context_hits` 转为 `ContextChunk(layer=KNOWLEDGE, trusted=False)` 列表。"""
    hits = state.get("context_hits") or []
    if not hits:
        return ()
    from repoforge_core.contexts import ContextChunk, ContextLayer

    chunks: list[ContextChunk] = []
    for rank, hit in enumerate(hits[:limit], start=1):
        raw_score = hit.get("score")
        # 若检索命中未显式带分，则按倒数排名赋予递减权重，保证预算裁剪优先保留靠前高相关片段
        score = float(raw_score) if raw_score is not None else round(1.0 / rank, 4)
        start_line = hit.get("start_line")
        end_line = hit.get("end_line")
        chunks.append(
            ContextChunk(
                layer=ContextLayer.KNOWLEDGE,
                text=(
                    f"来源通道={hit.get('source') or 'hybrid'}\n"
                    f"{str(hit.get('preview') or '')[:240]}"
                ),
                trusted=False,
                score=score,
                source=str(hit.get("file_path") or "") or None,
                start_line=int(start_line) if start_line is not None else None,
                end_line=int(end_line) if end_line is not None else None,
            )
        )
    return tuple(chunks)


# 同步函数：将 State 中的记忆列表经统一 XML 隔离封装为提示文本（保留给直接调用场景）
def _memory_block(state: SoftwareChangeState, limit: int = 5) -> str:
    """把记忆经 `<retrieved_context>` 防注入封装成提示文本；没有记忆时返回空串。"""
    chunks = list(_memory_chunks(state, limit=limit))
    if not chunks:
        return ""
    from repoforge_core.contexts import wrap_untrusted_context

    return "历史经验（来自之前的任务，仅供参考）：\n" + wrap_untrusted_context(chunks, kind="memory") + "\n\n"


def _rules_block(state: Any) -> str:
    """将 State 中的 L2 声明式仓库规则格式化为高优先级提示文本。"""
    rules = state.get("repo_rules") or []  # 取出 retrieve_context 节点加载的 L2 规则列表
    if not rules:  # 无规则时返回空串，避免往 Prompt 塞无效占位符
        return ""
    from repoforge_core.memory.rules import format_rules_prompt_block  # 延迟导入规则块渲染器

    return format_rules_prompt_block(rules)  # 渲染为带优先级声明的 Markdown 块


def _resolve_repo_root(services: GraphServices) -> Path | None:
    """获取当前任务绑定的仓库根目录（优先显式 repo_root，否则从 tool_executor.root 探测）。"""
    # 兼容两种注入方式：Worker 显式传 services.repo_root，或单测只传带 .root 属性的 executor
    candidate = services.repo_root or getattr(services.tool_executor, "root", None)
    if not candidate:
        return None
    root = Path(candidate).resolve()  # 解析为绝对路径
    return root if root.is_dir() else None  # 仅当目录真实存在时返回


def _build_structured_experience(state: SoftwareChangeState) -> str:
    """
    从已通过验证的 Run 状态提炼高信息密度结构化经验卡片（替代机械截断 diff[:200]）。

    包含：任务目标、根因诊断、实际改动文件、Repair Loop 踩坑教训与最终验证结论，
    确保写入 L4 长期记忆后，下次同类任务能直接复用排障思路而非一堆残缺 diff。
    """
    objective = (state.get("objective") or "").strip()  # 原始任务目标
    research = state.get("research_result") or {}  # 调研节点产出的根因分析
    changes = state.get("code_changes") or {}  # 编码节点产出的文件改动清单
    test_result = state.get("test_result") or {}  # 测试节点产出的测试与失败分析
    verification = state.get("verification_report") or {}  # 终审验证器产出的结论

    files = [str(f) for f in (changes.get("files_modified") or []) if f]  # 提取修改过的文件路径
    root_cause = str(research.get("root_cause") or "").strip()  # 提取根因描述
    repair_count = int(state.get("repair_count") or 0)  # 读取经历过的修复循环轮数
    analysis = test_result.get("analysis") or {}  # 读取测试失败分析结构
    verdict = str(verification.get("verdict") or "pass")  # 提取最终裁决

    lines = [f"目标：{objective}"]  # 经验卡片第 1 行：任务目标
    if root_cause:  # 第 2 行（可选）：根因定位，截断到 300 字保持精炼
        lines.append(f"根因：{root_cause[:300]}")
    if files:  # 第 3 行（可选）：最多列出前 10 个改动文件，方便后续按模块检索
        lines.append(f"修改文件：{', '.join(files[:10])}")
    if repair_count > 1:  # 若经历过不止 1 轮修复，说明中途踩过坑，重点提取修复教训沉淀下来
        fix_hint = ""
        if isinstance(analysis, dict):
            fix_hint = str(
                analysis.get("suggested_fix") or analysis.get("failure_analysis") or ""
            ).strip()
        lesson = f"经历 {repair_count} 轮修复通过" + (
            f"（教训：{fix_hint[:240]}）" if fix_hint else ""
        )
        lines.append(f"修复过程：{lesson}")
    lines.append(f"验证结果：{verdict}")  # 末行：客观验证结果
    return "\n".join(lines)  # 拼为紧凑多行结构化经验文本


# 异步函数：在工作流最终验证通过后，将本次任务的执行经验沉淀到长期记忆库中
async def _promote_experience(services: GraphServices, state: SoftwareChangeState) -> None:
    """任务成功后，把结构化可复用经验沉淀为 L4 长期记忆。"""
    # 未注入记忆晋升器（如单测或关闭记忆功能时）直接跳过
    if services.memory_promoter is None:
        return

    try:
        # 延迟导入记忆类型枚举和本地默认租户 ID，避免顶层模块耦合
        from repoforge_core.memory.models import MemoryType
        from repoforge_core.shared.infrastructure.orm_base import LOCAL_OWNER_ID

        # 读取任务目标作为记忆标题来源，若为空则无语义价值，放弃写入
        objective = (state.get("objective") or "").strip()
        if not objective:
            return

        # 解析仓库级作用域 UUID（若未绑定仓库则为 None）
        repository_id = UUID(services.repository_id) if services.repository_id else None
        # 优先按仓库粒度隔离记忆作用域，没有仓库时回退到用户级作用域 LOCAL_OWNER_ID
        scope_id = repository_id or LOCAL_OWNER_ID
        # 关联本次产生记忆的来源 Run ID（便于溯源审计）
        run_id = UUID(state["run_id"]) if state.get("run_id") else LOCAL_OWNER_ID
        # 调用结构化经验提炼器，生成高密度经验卡片（目标+根因+修改文件+修复教训+验证结论）
        content = _build_structured_experience(state)

        # 调用记忆晋升器：内部执行去重/质量门禁后晋升写入 L4 长期记忆表（EPISODIC 情景记忆）
        await services.memory_promoter.propose_and_promote(
            run_id=run_id,
            owner_id=LOCAL_OWNER_ID,
            scope_id=scope_id,
            repository_id=repository_id,
            proposed_type=MemoryType.EPISODIC,
            # 标题截断到 200 字符，防止超长任务描述撑爆数据库列宽
            title=objective[:200],
            content=content,
            # 经过 result_verifier 客观通过的经验赋予 0.85 高初始置信度
            confidence=0.85,
        )
    # 兜底容错：记忆属于增强能力，写入失败绝不能把已经通过验证的 Run 翻转为 failed
    except Exception:  # noqa: BLE001 - 记忆写入失败不影响 Run 结果
        return


# ═════════════════════════════════════════════════════════════════
# 3. 上下文压缩与模型输出容错解析
# ═════════════════════════════════════════════════════════════════


# 同步函数：将代码检索引擎召回的代码片段经统一 XML 隔离封装为提示词（保留给直接调用场景）
def _context_block(state: SoftwareChangeState, limit: int = 8) -> str:
    """把检索结果经 `<retrieved_context>` 防注入封装为提示文本。"""
    chunks = list(_knowledge_chunks(state, limit=limit))
    if not chunks:
        return "（未检索到相关代码，请自行用 repository.search_code 探索）"
    from repoforge_core.contexts import wrap_untrusted_context

    return wrap_untrusted_context(chunks, kind="knowledge")


# 同步函数：专门应对 LLM 输出不规范 JSON 的宽容解析器
def _parse_json_output(text: str) -> dict[str, Any]:
    """尽量从模型输出里抽出 JSON。（文档字符串略）"""
    text = (text or "").strip()
    if not text:
        return {}
    # 第一重尝试：假设模型非常听话，直接输出了合法的纯 JSON 字符串
    try:
        parsed = json.loads(text)
        # 确保返回值一定是字典；如果模型返回了 JSON 数组或纯数字，包装进 {"value": ...}
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except json.JSONDecodeError:
        pass  # 解析失败则进入第二重尝试

    # 第二重尝试：模型可能在 JSON 前后加了 "好的，结果如下：\n```json\n{...}\n```"
    # 定位第一个左花括号 `{` 和最后一个右花括号 `}`
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            # 截取花括号之间的子串再次尝试解析
            parsed = json.loads(text[start : end + 1])
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except json.JSONDecodeError:
            pass

    # 终极兜底：如果彻底无法解析为 JSON，不抛异常中断工作流，而是将原文截断后放入 "raw" 字段返回
    return {"raw": text[:2000]}


# ═════════════════════════════════════════════════════════════════
# 4. 核心执行器封装（Agent 循环运行与单步工具调用）
# ═════════════════════════════════════════════════════════════════


# 异步函数：在单个图节点内部启动并运行一次完整的 Agent 循环（ReAct / Tool-Calling 循环）
async def _run_agent(
    services: GraphServices,
    state: SoftwareChangeState,
    profile_key: str,
    objective: str,
    *,  # 强制后续参数必须以关键字参数（Keyword-only）形式传入，防止位置传参混淆布尔值
    allow_write: bool = False,
    node_key: str | None = None,
    allowed_tools_override: tuple[str, ...] | None = None,  # 可选：供 Multi-Agent 权限单调衰减强制收窄工具白名单
    max_model_tokens: int = 120_000,  # 可选：供 Multi-Agent 层级 BudgetReservation 强制收窄单子任务 Token 预算
    include_memories: bool = False,  # 是否通过 ContextEngine 注入 L4 长期记忆（不可信隔离层）
    include_knowledge: bool = True,  # 是否通过 ContextEngine 注入检索代码片段（不可信隔离层）
) -> dict[str, Any]:
    """在某个 Graph 节点里跑一次 Agent，并统一经 `ContextEngine` 装配分层防注入上下文。"""
    # 1. 获取当前角色的配置档案（如 researcher、planner、coder、reviewer）
    profile = _profile(profile_key)
    # 2. 确定节点名称（用于事件追踪），未指定时默认使用角色名
    node_key = node_key or profile_key

    # 3. 实例化 Agent 运行底座（Harness），根据 allow_write 动态切换安全策略引擎：
    #    - allow_write=False（调研/规划/审查阶段）：使用只读默认策略 default_policy()
    #    - allow_write=True（审批通过后的编码阶段）：使用允许沙箱内写入/执行的策略
    harness = AgentHarness(
        model=services.model,
        tool_registry=services.tool_registry,
        policy_engine=sandboxed_after_approval() if allow_write else default_policy(),
    )

    # 4. 组装本次节点执行的请求参数、分层上下文与资源预算（防止单个节点死循环消耗无限 Token）
    # 若上游（如 ParallelDAGExecutor）传入了权限衰减后的 allowed_tools_override，则严格使用收窄后的白名单；
    # 否则合并角色原生允许工具与本 Run 绑定的外部 MCP 工具（保序去重，最大化推理端 KV Cache 命中率）
    effective_allowed_tools = (
        tuple(dict.fromkeys(allowed_tools_override))
        if allowed_tools_override is not None
        else tuple(dict.fromkeys((*profile.allowed_tools, *services.mcp_tool_names)))
    )
    request = AgentRequest(
        run_id=UUID(state.get("run_id") or str(uuid4())),  # 关联主工作流 Run ID
        node_execution_id=uuid4(),  # 为当前节点的本次执行生成唯一 ID
        objective=objective,  # 当前节点的具体任务提示词
        context_refs=(),  # 上下文引用（此处为空元组）
        allowed_tools=effective_allowed_tools,  # 限制该角色只能看到和调用白名单内的内置工具与已绑定 MCP 工具
        budget={
            "max_model_tokens": max(1, int(max_model_tokens)),
            "max_tool_calls": 40,
        },  # 硬性护栏：受子任务预留预算或全局上限约束
        # L2 仓库硬规则固定走 ContextEngine 静态层（放 system 吃满 Prompt Cache）；
        # L4 长期记忆与代码检索片段走不可信隔离层（自动 XML 防逃逸转义 + 按分预算裁剪）
        rules_context=_rules_block(state),
        memory_chunks=_memory_chunks(state) if include_memories else (),
        knowledge_chunks=_knowledge_chunks(state) if include_knowledge else (),
    )

    # 5. 发送“节点开始”事件，通知前端更新 UI 进度条
    await _emit(services, "node.started", {"node": node_key, "agent": profile.key})

    # 6. 启动 Agent 循环，直到模型主动结束或触发 budget 上限
    result = await harness.execute(
        request=request,
        profile=profile,
        tool_executor=services.tool_executor,
        emit_event=services.emit,
    )

    # 7. 根据执行结果发送“节点完成”或“节点失败”事件，附带 Token 消耗与迭代轮数统计
    await _emit(
        services,
        "node.completed" if result.success else "node.failed",
        {
            "node": node_key,
            "agent": profile.key,
            "success": result.success,
            "usage": result.usage,
            "iterations": result.output.get("iterations"),
            "reason": result.output.get("reason"),
        },
    )

    # 8. 将 Agent 输出解析为结构化字典返回给 Graph 节点函数
    return {
        "success": result.success,
        "output": _parse_json_output(
            str(result.output.get("content", ""))
        ),  # 容错解析后的 JSON 字典
        "text": str(result.output.get("content", "")),  # 原始输出文本
        "usage": result.usage,  # Token 用量统计
    }


# 异步函数：不经过 LLM，直接由代码在节点中确定性地调用某个底层工具（例如直接跑 git diff 或 pytest）
async def _tool(services: GraphServices, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """调用一次工具并返回 data（失败时返回 {"error": ...}）。"""
    # 调用工具执行器协议
    result = await services.tool_executor(name, args)
    # 防御性校验：防止底层工具实现不规范返回了非字典类型
    if not isinstance(result, dict):
        return {"error": "工具返回了非结构化结果"}
    # 约定外层通信格式为 {"ok": bool, "data": ..., "error": ...}
    if result.get("ok") is False:
        return {"error": result.get("error", "未知错误")}
    # 提取业务数据载荷，并确保始终返回字典结构
    data = result.get("data")
    return data if isinstance(data, dict) else {"value": data}


def _normalize_rel_path(path: str) -> str:
    """归一化相对路径：仅剥离前导 `./`，绝不使用 lstrip('./') 以免误剥 `.env` / `.git` 的点号导致安全绕过。"""
    p = path.replace("\\", "/").strip()  # 统一转为 POSIX 正斜杠并去首尾空白
    while p.startswith("./"):  # 精确剥离一个或多个 "./"，完整保留 ".env" 等隐藏文件的前导点
        p = p[2:]
    return p


# 跑测试/静态检查时自动生成的运行时缓存目录，不属于代码改动越界，应在 Scope Drift 守卫中过滤
_RUNTIME_NOISE_PARTS: frozenset[str] = frozenset(
    {".pytest_cache", "__pycache__", ".ruff_cache", ".mypy_cache"}
)


def _is_runtime_noise_path(norm_path: str) -> bool:
    """判断路径是否为测试/编译期产生的缓存噪声文件（如 .pytest_cache/... 或 *.pyc）。"""
    parts = norm_path.split("/")  # 按目录层级切分
    return norm_path.endswith(".pyc") or any(part in _RUNTIME_NOISE_PARTS for part in parts)


# 计划变更项允许的合法动作枚举白名单
_ALLOWED_PLAN_ACTIONS: frozenset[str] = frozenset({"modify", "create", "delete"})

# 复杂度路由器：预编译正则，从自然语言需求中提取显式代码文件路径（如 app/services/order.py 或 calc.py）
import re as _re

_FILE_MENTION_RE = _re.compile(
    r"(?<![A-Za-z0-9_./\\-])"
    r"((?:[A-Za-z0-9_.-]+[/\\])*[A-Za-z0-9_.-]+\.(?:py|ts|tsx|js|jsx|go|rs|java|md|json|yaml|yml|toml|sql))"
    r"(?![A-Za-z0-9_./\\-])"
)
# 命中以下复杂/跨模块关键词时，强制走完整 11 节点 Full Path（绝不走 Fast Path 冒险跳调研）
_COMPLEX_TASK_KEYWORDS: tuple[str, ...] = (
    "重构",
    "架构",
    "迁移",
    "多文件",
    "跨模块",
    "多个文件",
    "全局",
    "重写",
    "refactor",
    "architecture",
    "migrate",
    "migration",
    "multi-file",
    "multiple files",
    "across",
    "breaking change",
)


def _extract_mentioned_files(objective: str) -> list[str]:
    """从任务描述中提取显式提到的相对代码文件路径（保序去重）。"""
    # 保存提取并规范化后的文件路径列表（保持首次出现顺序）
    found: list[str] = []
    # 使用预编译正则扫描任务文本中的全部疑似代码文件路径
    for match in _FILE_MENTION_RE.findall(objective or ""):
        # 统一正斜杠并去掉开头的 "./"，避免路径格式差异造成重复计数
        norm = _normalize_rel_path(match)
        # 仅在路径非空且尚未收录时追加，实现保序去重
        if norm and norm not in found:
            found.append(norm)
    return found


def classify_task_complexity(
    objective: str,  # 用户任务描述
    *,
    repo_root: Path | None = None,  # 当前隔离工作区根目录（用于核验目标文件真实存在）
    context_hits: list[dict[str, Any]] | None = None,  # 检索召回列表（仅在显式强制 fast 模式时作兜底）
    routing_mode: str = "auto",  # "auto"（自动判定）| "fast"（强制轻量）| "full"（强制完整）
    enable_fast_path: bool = True,  # 全局开关
) -> tuple[Literal["fast", "full"], str, list[str]]:
    """
    零 LLM 成本的任务复杂度路由器（Fast Path vs Full Path）。

    设计理念（对标 Claude Code 轻量直出 vs Devin 完整研发流水线）：
    - 走 **Fast Path**（跳过 `research_agent` 与 `plan_agent` 两轮 LLM，由 `fast_plan` 确定性合成单文件计划，
      但仍完整保留 `plan_verifier` → `approval_gate` → `coding_agent` → `test_agent` → `review_agent` → `result_verifier`
      全部安全与验证闭环）必须同时满足：
      1. 未关闭 `enable_fast_path`，且 `routing_mode != "full"`；
      2. 任务描述简洁（<= 280 字）且不含重构/跨模块/多文件等高风险关键词；
      3. 任务中**明确指定了恰好 1 个**在工作区物理存在且未命中安全黑名单的目标文件。
    - 其余一切情况（未指明具体文件、涉及 >=2 个文件、重构/架构变更等）一律走 **Full Path**，
      先做完整代码调研与架构规划，宁保守不冒进。
    """
    # 规范化外部传入的路由模式字符串，缺省为 "auto"
    mode = (routing_mode or "auto").strip().lower()
    # 若全局关闭了 Fast Path 或调用方显式指定 "full"，直接走完整研发流水线
    if not enable_fast_path or mode == "full":
        return "full", "配置要求走完整 11 节点研发流程", []

    # 清洗任务文本并准备小写副本，供中英文关键词匹配使用
    text = (objective or "").strip()
    lowered = text.lower()
    # 复用安全策略引擎，统一拦截 .env / .git/config / ../ 等受保护路径
    policy = default_policy()

    # 提取需求中显式提及的全部代码文件路径；只要命中任一敏感路径就强制走完整校验链路
    mentioned = _extract_mentioned_files(text)
    if any(policy._has_forbidden_target({"path": p}) for p in mentioned):
        return "full", "任务提及受保护路径，强制走完整校验链路", []

    # 校验显式提及的文件是否在隔离工作区中真实存在，同时防止路径穿越逃逸出 repo_root
    existing_targets: list[str] = []
    if repo_root is not None:
        # 解析工作区根目录的真实物理绝对路径
        root_resolved = repo_root.resolve()
        for rel in mentioned:
            # 拼接并解析候选文件的真实物理路径（消除 .. 和符号链接）
            candidate = (root_resolved / rel).resolve()
            try:
                # 确认目标路径严格落在工作区根目录之内，否则视为越界跳过
                candidate.relative_to(root_resolved)
            except ValueError:
                continue
            # 仅收录磁盘上真实存在的普通文件（排除目录与模型/用户拼错的不存在文件）
            if candidate.is_file():
                existing_targets.append(rel)

    # 分支 A：调用方显式强制指定 fast 模式 —— 优先取唯一存在文件，否则退回检索 Top-1 非敏感文件
    if mode == "fast":
        if len(existing_targets) == 1:
            return "fast", f"显式指定 Fast Path，锁定单文件 `{existing_targets[0]}`", existing_targets
        # 从前序检索命中结果中挑选排名最高且未命中敏感黑名单的文件作为兜底目标
        top_hit = next(
            (
                _normalize_rel_path(str(h.get("file_path") or ""))
                for h in (context_hits or [])
                if h.get("file_path")
                and not policy._has_forbidden_target({"path": str(h.get("file_path"))})
            ),
            "",
        )
        if top_hit:
            return "fast", f"显式指定 Fast Path，采用检索 Top-1 文件 `{top_hit}`", [top_hit]
        # 既没指名存在文件也没有检索命中时，安全降级回完整流程
        return "full", "显式 Fast Path 未能定位唯一目标文件，自动回退完整流程", []

    # 分支 B：默认自动判定（mode == "auto"）—— 严格收敛 Fast Path 触发条件，宁保守不冒进
    if any(kw in lowered for kw in _COMPLEX_TASK_KEYWORDS):
        return "full", "需求包含重构/跨模块/多文件特征，走完整 11 节点流程", []
    # 长需求通常蕴含多步骤隐含约束，走完整调研与规划更稳妥
    if len(text) > 280:
        return "full", "需求描述较长（>280字），走完整调研与规划流程", []
    # 唯一满足 Fast Path 的黄金条件：需求只提到了 1 个文件，且该文件在工作区真实存在
    if len(mentioned) == 1 and len(existing_targets) == 1:
        return (
            "fast",
            f"检测到明确单文件局部改动 `{existing_targets[0]}`，走 Fast Path 跳过调研与规划",
            existing_targets,
        )
    # 提及多个文件时走完整规划，审批通过后由 coding_agent 自动触发 Multi-Agent 并行修改
    if len(mentioned) > 1:
        return "full", f"需求涉及多个文件（{len(mentioned)} 个），走完整规划与多智能体并行链路", []
    # 未指明具体目标文件时必须先由 research_agent 定位根因
    return "full", "需求未显式指明单一目标文件，需先由 research_agent 定位根因", []


def validate_plan_deterministic(
    plan: dict[str, Any], *, repo_root: Path | None = None
) -> tuple[bool, list[dict[str, Any]], list[str]]:
    """
    真·确定性计划校验器（零 LLM 依赖，在审批门之前先拦下模型幻觉与越权计划）：

    1. 至少包含 1 个有效变更项，每项必须含非空 path；
    2. action 必须属于 modify / create / delete（缺省按 modify）；
    3. 调用 PolicyEngine 拦截受保护或越界路径（.env / .git/config / ../ 等）；
    4. 当 action == "modify" 且提供了 repo_root 时，核验目标文件在仓库中真实存在
       （拦住模型编造不存在文件路径的幻觉）。
    """
    raw_changes = plan.get("changes") or []  # 取出模型规划的变更列表
    valid_changes: list[dict[str, Any]] = []  # 收集通过全部校验并规范化后的变更项
    errors: list[str] = []  # 收集具体错误清单（失败时会回注给 plan_agent 做 Reflexion 修正）
    policy = default_policy()  # 复用安全策略引擎的禁止路径规则

    if not isinstance(raw_changes, list) or not raw_changes:  # 空计划或非数组直接判非法
        return False, [], ["changes 数组为空，至少需要 1 个具体文件变更项"]

    for idx, item in enumerate(raw_changes, start=1):  # 逐项校验每条文件变更声明
        if not isinstance(item, dict):  # 变更项必须是对象字典
            errors.append(f"第 {idx} 项变更不是对象")
            continue
        raw_path = str(item.get("path") or "").strip()  # 提取路径字段
        if not raw_path:
            errors.append(f"第 {idx} 项变更缺少 path 字段")
            continue

        norm_path = _normalize_rel_path(raw_path)  # 安全归一化相对路径
        action = str(item.get("action") or "modify").strip().lower()  # 缺省动作默认为 modify
        if action not in _ALLOWED_PLAN_ACTIONS:  # 拦截模型胡编的动作名（如 "refactor_all"）
            errors.append(
                f"变更 `{norm_path}` 的 action `{action}` 非法，只允许 modify/create/delete"
            )
            continue

        if policy._has_forbidden_target({"path": norm_path}):  # 校验是否触碰敏感文件（.env/.ssh/.. 等）
            errors.append(f"变更 `{norm_path}` 命中安全禁止路径（敏感文件或路径逃逸）")
            continue

        if repo_root is not None:  # 若绑定了真实工作区，则进一步做物理文件系统核验
            resolved = (repo_root / norm_path).resolve()
            try:
                resolved.relative_to(repo_root.resolve())  # 符号链接/路径穿越二次容器检查
            except ValueError:
                errors.append(f"变更 `{norm_path}` 指向工作区外部")
                continue
            if action == "modify" and not resolved.is_file():  # 声称 modify 但文件根本不存在 -> 精准拦截路径幻觉
                errors.append(
                    f"计划要求 modify `{norm_path}`，但该文件在仓库中不存在（若是新建请改用 action='create'）"
                )
                continue

        valid_changes.append({**item, "path": norm_path, "action": action})  # 记录归一化后的合法项

    is_valid = len(valid_changes) > 0 and len(errors) == 0  # 零错误且至少 1 项合法才放行进入人工审批
    return is_valid, valid_changes, errors


def check_plan_scope_drift(plan: dict[str, Any], files_modified: list[str]) -> list[str]:
    """
    计划范围守卫（Plan Scope Drift Check，防止 Coding Agent 擅自修改未经人工批准的计划外文件）：
    返回实际改动但未在已批准计划中声明的文件列表（自动忽略 pytest/python 缓存噪声）。
    """
    planned = {  # 构建已批准计划的文件路径白名单集合
        _normalize_rel_path(str(c.get("path") or ""))
        for c in (plan.get("changes") or [])
        if isinstance(c, dict) and c.get("path")
    }
    if not planned:  # 计划为空时不做越界比较
        return []
    out_of_scope: list[str] = []  # 收集计划外被修改的文件
    for raw in files_modified:
        if not raw:
            continue
        norm = _normalize_rel_path(str(raw))
        if _is_runtime_noise_path(norm):  # 过滤 .pytest_cache / __pycache__ / *.pyc 等测试副产物
            continue
        if norm not in planned:  # 改动落在批准范围之外 -> 记入越界清单（将在 review/verifier 阶段拦截）
            out_of_scope.append(norm)
    return sorted(set(out_of_scope))  # 去重排序返回


def should_trigger_replan(state: SoftwareChangeState) -> bool:
    """
    判断是否应触发有限次动态重规划（Dynamic Re-plan）：
    当测试失败、test_agent 定位到的 `suspected_files` 指向当前已批准计划之外的文件、
    且 `replan_count < 1` 时，路由回 `plan_agent` 修订计划并重新过审批门（防止范围漂移又兼顾自愈）。
    """
    if int(state.get("replan_count", 0)) >= 1:  # 硬上限：单次 Run 最多动态重规划 1 次，防止规划-编码无限振荡
        return False
    test_result = state.get("test_result") or {}
    if test_result.get("passed", True):  # 测试通过无需重规划
        return False
    analysis = test_result.get("analysis")
    if not isinstance(analysis, dict):  # 无结构化失败分析时走普通 Repair Loop
        return False
    suspected = [  # 提取测试失败归因报告指出的疑似故障文件列表
        _normalize_rel_path(str(f))
        for f in (analysis.get("suspected_files") or [])
        if str(f).strip()
    ]
    if not suspected:
        return False
    planned = {  # 取出当前已批准计划覆盖的文件集合
        _normalize_rel_path(str(c.get("path") or ""))
        for c in ((state.get("implementation_plan") or {}).get("changes") or [])
        if isinstance(c, dict) and c.get("path")
    }
    # 只要至少有一个疑似故障文件不在原计划范围内，就说明“局部修代码修不好，必须先扩充计划再审批”
    return any(f not in planned for f in suspected)


def _plan_retry_feedback_block(state: SoftwareChangeState) -> str:
    """
    计划重试 / 动态重规划时的确定性反馈构造器（Reflexion 反思上下文）。
    """
    blocks: list[str] = []  # 收集不同场景下的反思提示块

    # 场景 A：动态 Re-plan（执行完原计划后单测失败，且根因落在计划外文件）
    test_result = state.get("test_result") or {}
    # 触发条件：已有测试结果、测试未通过、且至少已经执行过 1 轮编码（repair_count > 0）
    if (
        test_result
        and not test_result.get("passed", True)
        and int(state.get("repair_count", 0)) > 0
    ):
        # 提取 test_agent 产出的结构化失败根因分析（含 suspected_files 与 suggested_fix）
        analysis = test_result.get("analysis") or {}
        # 组装动态重规划指令块，将失败分析截断至 1200 字嵌入 Prompt 防止上下文膨胀
        blocks.append(
            "【触发动态重规划（Re-plan）——原计划执行后测试失败】\n"
            f"测试失败分析：{json.dumps(analysis, ensure_ascii=False)[:1200]}\n"
            f"请根据新发现的关联文件补充/修订修改计划（确保覆盖所有需要改动的真实文件）。"
        )

    # 场景 B：上一次计划未通过 plan_verifier 的确定性规则校验（如路径不存在/命中敏感文件）
    attempt = int(state.get("plan_attempt", 0))  # 已尝试规划的次数
    val_errors = state.get("plan_validation_errors") or []  # 确定性校验器记录的错误原因列表
    # 仅在非首次规划且上一版计划校验未通过时注入纠错反馈
    if attempt > 0 and not state.get("plan_valid"):
        # 将上一版失败计划序列化并截断至 1000 字，让模型对照原文修正错误字段
        prev = json.dumps(state.get("implementation_plan") or {}, ensure_ascii=False)[:1000]
        # 格式化具体错误原因清单（最多展示 6 条）；若错误列表为空则给出兜底提示
        err_text = (
            "\n".join(f"- {e}" for e in val_errors[:6])  # 最多展示 6 条明确错误原因
            if val_errors
            else "- changes 数组为空或缺少有效的 path 字段"
        )
        # 拼接 Reflexion 反思提示块，明确指出失败轮次、违规原因与上次输出摘要
        blocks.append(
            f"【上一次计划（第 {attempt} 次尝试）未通过校验（确定性规则）】\n"
            f"具体原因：\n{err_text}\n"
            f"上次输出摘要：{prev}\n"
            "请修正上述问题并严格返回合法的 JSON 计划。"
        )

    return ("\n\n".join(blocks) + "\n\n") if blocks else ""  # 无反馈时返回空串


def _repair_feedback_block(state: SoftwareChangeState) -> str:
    """
    自动修复循环（Repair Loop）的闭环反馈注入。

    当测试失败或审查未通过打回 coding_agent 时，把真实客观失败证据
    （pytest 退出码与日志尾部、test_agent 根因分析、review_agent 审查意见、当前 Diff）
    结构化注入下一轮提示词，让模型针对性定点修复，而不是盲目从头重写。
    """
    repair_count = int(state.get("repair_count", 0))  # 读取当前已进入第几轮修复
    if repair_count <= 0:  # 首轮编码没有历史失败反馈，返回空串
        return ""

    sections: list[str] = [  # 显式标明当前修复轮次，强化模型聚焦已有错误
        f"【自动修复第 {repair_count + 1} 轮——请严格根据以下失败反馈针对性修复】"
    ]

    # 1. 注入客观单元测试失败证据（退出码、报错信息、标准输出/错误尾部与失败分析）
    test_result = state.get("test_result") or {}
    if test_result and not test_result.get("passed", True):
        exit_code = test_result.get("exit_code")  # 测试进程退出码（0 通过、1 断言失败、2 语法/导入错等）
        err = test_result.get("error")  # 工具级执行异常（如超时、命令不存在）
        stdout_tail = (test_result.get("stdout_tail") or "")[-1200:]  # 取尾部 1200 字（pytest 断言失败通常在末尾）
        stderr_tail = (test_result.get("stderr_tail") or "")[-600:]  # 取 stderr 尾部 600 字
        analysis = test_result.get("analysis")  # test_agent 生成的根因与修复建议
        # 追加失败摘要标题
        sections.append(f"1. 单元测试未通过（exit_code={exit_code}）：")
        if err:  # 若存在工具层执行错误，优先呈现
            sections.append(f"   执行错误：{err}")
        if stdout_tail:  # 附加标准输出末尾（含失败用例名与断言 diff）
            sections.append(f"   stdout 尾部：\n{stdout_tail}")
        if stderr_tail:  # 附加标准错误输出末尾（含 Traceback 或环境报错）
            sections.append(f"   stderr 尾部：\n{stderr_tail}")
        if analysis:  # 附加 test_agent 提炼的结构化诊断 JSON（截断至 1200 字）
            sections.append(
                f"   测试失败根因分析：{json.dumps(analysis, ensure_ascii=False)[:1200]}"
            )

    # 2. 注入代码审查打回意见（如存在逻辑缺陷、范围漂移或安全问题）
    review_result = state.get("review_result") or {}
    if review_result and not review_result.get("approved", True):
        concerns = review_result.get("concerns") or []  # 审查提出的具体问题条目列表
        summary = review_result.get("summary") or ""  # 审查总体说明文本
        sections.append("2. 代码审查未通过：")
        if concerns:  # 最多列出前 8 条问题，防止超长列表稀释重点
            sections.append("   问题清单：\n" + "\n".join(f"   - {c}" for c in concerns[:8]))
        if summary:  # 附加截断后的审查摘要
            sections.append(f"   审查摘要：{summary[:500]}")

    # 3. 注入当前工作区已有的 git diff 预览，帮助模型基于已有增量继续微调而非推倒重来
    prev_diff = ((state.get("code_changes") or {}).get("diff") or "")[:2000]
    if prev_diff:
        sections.append(f"3. 当前工作区已有改动（git diff 预览）：\n```diff\n{prev_diff}\n```")

    return "\n".join(sections) + "\n\n"  # 拼接返回给 coding_agent 节点的 Prompt 头部


# ═════════════════════════════════════════════════════════════════
# 软件变更工作流的节点
# ═════════════════════════════════════════════════════════════════


def _make_software_change_nodes(services: GraphServices) -> dict[str, Any]:
    """
    构造所有节点函数。

    为什么用工厂函数？
    因为节点需要访问 services（模型、工具、发射器）。
    把 services 放进闭包，比在每个节点签名里传参更干净，
    LangGraph 也只要求节点是 "state -> dict" 的可调用对象。
    """

    # ── 节点 1：输入校验（图入口第一道零成本防线）───────────────────
    async def validate_input(state: SoftwareChangeState) -> dict[str, Any]:
        """校验输入：目标不能为空。"""
        # 提取用户目标并去掉首尾空白字符
        objective = (state.get("objective") or "").strip()
        # 如果目标为空，发出告警事件并返回 failed 状态，后续条件边会直接路由到 finalize 节省所有 LLM 开销
        if not objective:
            await _emit(services, "run.warning", {"message": "任务目标为空"})
            return {"error_message": "任务目标不能为空", "status": "failed"}
        # 上报 validate_input 节点完成事件
        await _emit(services, "node.completed", {"node": "validate_input"})
        # 初始化运行态与所有循环计数器（修复轮数、规划尝试次数、动态重规划次数全部归零）
        return {"status": "running", "repair_count": 0, "plan_attempt": 0, "replan_count": 0}

    # ── 节点 2：三源上下文装配（代码混合检索 + L4 长期记忆 + L2 仓库硬规则）──
    async def retrieve_context(state: SoftwareChangeState) -> dict[str, Any]:
        """
        检索相关代码 + 相关长期记忆。

        有检索引擎就走三路混合检索；没有（例如仓库还没索引）
        就返回空，让 Agent 自己用 search_code 工具去探索。

        长期记忆是"跨 Run 的经验"（项目约定、历史踩坑、用户偏好），
        和代码检索互补：
        - 代码检索回答"这段逻辑在哪"；
        - 记忆检索回答"上次改这里踩过什么坑"。
        两者都失败也不影响主流程——它们是增强，不是前提。
        """
        # 初始化代码检索命中列表与检索耗时/路数追踪字典
        hits: list[dict[str, Any]] = []
        trace: dict[str, int] = {}

        # 第一路上下文：当注入了混合检索引擎且存在有效 repository_id 时执行检索
        if services.retrieval is not None and services.repository_id:
            try:
                # 延迟导入检索请求与追踪对象，减少顶层依赖
                from repoforge_core.retrieval.engine import RetrievalRequest, RetrievalTrace

                # 构造检索请求：以任务目标为 query，召回当前仓库最相关的 top_k=10 个代码片段
                request = RetrievalRequest(
                    query=state.get("objective", ""),
                    repository_id=UUID(services.repository_id),
                    top_k=10,
                )
                # 创建本次检索的观测轨迹对象，用于统计符号/关键词/向量三路各自的召回贡献
                retrieval_trace = RetrievalTrace(query=request.query)
                # 异步执行三路混合检索与 RRF 融合排序
                results = await services.retrieval.search(request, retrieval_trace)
                # 转为轻量字典列表写入 State（满足可 JSON 序列化与 checkpoint 持久化要求）
                hits = [hit.to_dict() for hit in results]
                # 提取追踪汇总指标（如各路召回条数与总耗时）
                trace = retrieval_trace.summary()
            except Exception as exc:  # noqa: BLE001 - 检索失败不应该让整轮任务报废
                # 优雅降级：检索组件故障时记录告警事件但不抛异常，后续 Agent 仍可用 search_code 自主探索
                trace = {"error": 1}
                await _emit(services, "run.warning", {"message": f"检索失败: {exc}"})

        # 第二路上下文：检索 L4 跨任务长期记忆（历史排障经验、项目习惯），内部自带容错降级
        memory_hits = await _retrieve_memories(services, state)

        # 第三路上下文：加载 L2 声明式仓库硬规则（REPOFORGE.md / AGENTS.md / CLAUDE.md + 路径触发规则）
        repo_rules: list[dict[str, Any]] = []
        repo_root = _resolve_repo_root(services)
        if repo_root is not None:
            # 延迟导入声明式规则加载器
            from repoforge_core.memory.rules import load_declarative_rules

            # 提取本次检索命中的文件路径集合，供规则引擎按 glob 路径精确激活目录级规则（如 frontend/*.md）
            active_paths = [str(h.get("file_path") or "") for h in hits if h.get("file_path")]
            # 加载全局规则 + 路径触发规则，并转为轻量状态列表
            rules_res = load_declarative_rules(repo_root, active_paths=active_paths)
            repo_rules = rules_res.to_state_list()

        # 上报上下文检索节点完成事件，向前端暴露三路上下文的命中条数统计
        await _emit(
            services,
            "node.completed",
            {
                "node": "retrieve_context",
                "hits": len(hits),
                "repo_rules": len(repo_rules),
                "memory_hits": len(memory_hits),
                "trace": trace,
            },
        )
        # 返回增量状态，供后续 research/plan/coding/review 节点按需读取
        return {
            "context_hits": hits,
            "context_trace": trace,
            "repo_rules": repo_rules,
            "memory_hits": memory_hits,
        }

    # ── 节点 2.5：复杂度路由器（零 LLM 判定 Fast Path vs Full Path）──
    async def complexity_router(state: SoftwareChangeState) -> dict[str, Any]:
        """按任务复杂度与目标文件确定性，分流至轻量 Fast Path 或完整 11 节点 Full Path。"""
        # 获取当前工作区物理路径，供路由器核验需求提及的文件真实存在
        repo_root = _resolve_repo_root(services)
        # 调用零 LLM 规则分类器，得到：(选中路径 "fast"|"full", 决策理由, 锁定的单文件目标列表)
        path, reason, targets = classify_task_complexity(
            state.get("objective", ""),
            repo_root=repo_root,
            context_hits=state.get("context_hits") or [],
            routing_mode=state.get("routing_mode", "auto"),
            enable_fast_path=services.enable_fast_path,
        )
        # 发射路由审计事件，便于 Trace 面板与前端展示“为何走 Fast Path 或 Full Path”
        await _emit(
            services,
            "workflow.routed",
            {
                "node": "complexity_router",
                "execution_path": path,
                "reason": reason,
                "target_files": targets,
            },
        )
        # 将路由结果写回图状态，供条件边 route_after_complexity 与后续 fast_plan 消费
        return {
            "execution_path": path,
            "routing_reason": reason,
            "fast_target_files": targets,
        }

    # ── 节点 2.6：Fast Path 确定性单文件计划合成器（省去 research + plan 两轮 LLM 成本）──
    async def fast_plan(state: SoftwareChangeState) -> dict[str, Any]:
        """
        轻量单文件快速通道：零 LLM 合成结构化单文件修改计划，随后仍完整走
        `plan_verifier → approval_gate → coding_agent → test_agent → review_agent → result_verifier`
        保证安全边界与验证质量零妥协。
        """
        # 读取复杂度路由器锁定的唯一目标文件列表
        targets = list(state.get("fast_target_files") or [])
        # 提取并清洗用户原始需求文本，用于填充轻量计划摘要与变更说明
        objective = (state.get("objective") or "").strip()
        # 确定性构造与 plan_agent 同构的 JSON 计划字典，使下游校验器与审批门无缝复用
        plan = {
            "summary": f"[Fast Path] 单文件快速修改：{objective[:200]}",
            "changes": [
                {
                    "path": p,
                    "action": "modify",
                    "description": objective[:300],
                    "risk": "low",
                }
                for p in targets
            ],
            "test_commands": [services.test_profile],
            "rollback": f"git checkout -- {' '.join(targets)}" if targets else "git checkout -- .",
        }
        # 上报节点完成事件，标记该计划由 Fast Path 确定性产出
        await _emit(
            services,
            "node.completed",
            {
                "node": "fast_plan",
                "execution_path": "fast",
                "changes": len(plan["changes"]),
            },
        )
        # 写入标准 implementation_plan 字段，并递增 plan_attempt 计数
        return {
            "implementation_plan": plan,
            "plan_attempt": int(state.get("plan_attempt", 0)) + 1,
        }

    # ── 节点 3：只读调研 Agent（先搞清楚代码现状与根因，再动手规划）──
    async def research_agent(state: SoftwareChangeState) -> dict[str, Any]:
        """研究阶段：定位相关文件、理解现状、分析根因。"""
        # 组装调研提示词：L2 硬规则、L4 长期记忆与检索代码片段均交由 _run_agent -> ContextEngine 统一分层防注入注入
        objective = (
            f"任务目标：{state.get('objective')}\n\n"
            "请结合上方受控上下文中的历史经验与检索代码（如未命中请主动用 repository.search_code 探索），"
            "使用只读工具（搜索、读文件、查符号）深入研究，然后只输出一个 JSON，字段：\n"
            '{"relevant_files": [...], "key_symbols": [...], '
            '"current_behavior": "...", "root_cause": "...", "confidence": 0.0}'
        )
        # 启动 research_agent（默认 allow_write=False，安全策略层强制只读，并注入 L4 长期记忆与代码检索层）
        result = await _run_agent(
            services,
            state,
            "research_agent",
            objective,
            include_memories=True,
            include_knowledge=True,
        )
        # 提取容错解析后的 JSON 字典；若为空则兜底空字典
        research = result["output"] or {}
        # 补齐关键默认字段，避免下游节点读取时出现 KeyError 或类型缺失
        research.setdefault("relevant_files", [])
        # 若模型未输出置信度，成功时给保守默认值 0.4，失败时给 0.0
        research.setdefault("confidence", 0.4 if result["success"] else 0.0)
        # 将调研结果写入 State
        return {"research_result": research}

    # ── 节点 4：规划 Agent（产出可供确定性校验和人工审批的结构化修改计划）──
    async def plan_agent(state: SoftwareChangeState) -> dict[str, Any]:
        """计划阶段：产出"改哪些文件、怎么改、怎么验"的可审阅计划。"""
        # 序列化上一阶段的调研结论并截断至 3000 字，防止大对象占满规划模型上下文窗口
        research = json.dumps(state.get("research_result", {}), ensure_ascii=False)[:3000]
        # 构造 Reflexion 反思反馈块（若是首次规划则为空串；若是校验打回或动态 Re-plan 则包含具体失败原因）
        retry_feedback = _plan_retry_feedback_block(state)
        # 判断本次进入 plan_agent 是否属于“编码+测试失败后触发的动态重规划（Re-plan）”
        is_replan = int(state.get("repair_count", 0)) > 0 and not (
            state.get("test_result") or {}
        ).get("passed", True)
        # 组装规划提示词（L2 硬规则与检索代码片段由 ContextEngine 统一分层防注入注入）
        objective = (
            f"任务目标：{state.get('objective')}\n\n"
            f"{retry_feedback}"
            f"研究结论：{research}\n\n"
            "请输出一个 JSON 计划，字段：\n"
            '{"summary": "...", "changes": ['
            '{"path": "...", "action": "modify|create", '
            '"description": "...", "risk": "low|medium|high"}], '
            '"test_commands": ["..."], "rollback": "..."}'
        )
        # 运行 planning_agent 角色（只读策略）；node_key 显式传 "plan_agent" 以匹配图节点名和前端展示
        result = await _run_agent(
            services, state, "planning_agent", objective, node_key="plan_agent"
        )
        # 取出容错解析后的计划字典，并补齐基础字段默认值
        plan = result["output"] or {}
        plan.setdefault("changes", [])
        # 若模型未按要求填 summary（例如退化成了 raw 文本），截取原文前 500 字作为摘要兜底
        plan.setdefault("summary", plan.get("raw", "")[:500])
        # 规划尝试计数 +1（供 route_after_plan_verify 在 >=3 次时熔断）
        attempt = int(state.get("plan_attempt", 0)) + 1
        # 若属于动态重规划，则 replan_count +1（供 should_trigger_replan 限制最多重规划 1 次）
        replan_count = int(state.get("replan_count", 0)) + (1 if is_replan else 0)
        # 动态重规划时额外发射专用事件，方便前端在时间线上高亮“系统触发了动态重规划”
        if is_replan:
            await _emit(
                services,
                "plan.replanned",
                {"replan_count": replan_count, "changes": len(plan.get("changes") or [])},
            )
        # 返回更新后的计划与计数器状态
        return {
            "implementation_plan": plan,
            "plan_attempt": attempt,
            "replan_count": replan_count,
        }

    # ── 节点 5：确定性计划校验器（零 LLM 成本，在人审前拦截路径幻觉与敏感文件越权）──
    async def plan_verifier(state: SoftwareChangeState) -> dict[str, Any]:
        """
        真·确定性计划校验器：
        校验 changes 非空、action 合法、无安全禁止路径、且 modify 目标文件真实存在。
        """
        # 取出 plan_agent 刚刚生成的计划
        plan = state.get("implementation_plan") or {}
        # 获取工作区物理根目录，供校验器核实 modify 目标文件是否在磁盘上真实存在
        repo_root = _resolve_repo_root(services)
        # 执行纯规则校验，返回：(是否全部合法, 规范化后的合法变更项列表, 错误详情列表)
        valid, valid_changes, errors = validate_plan_deterministic(plan, repo_root=repo_root)
        # 上报校验结果事件（错误列表最多截取前 5 条展示）
        await _emit(
            services,
            "node.completed",
            {
                "node": "plan_verifier",
                "valid": valid,
                "changes": len(valid_changes),
                "errors": errors[:5],
            },
        )
        # 更新校验标志、错误清单，并用路径归一化后的 valid_changes 覆盖原 changes 列表
        return {
            "plan_valid": valid,
            "plan_validation_errors": errors,
            "implementation_plan": {**plan, "changes": valid_changes},
        }

    # ── 节点 6：人工审批门（Human-in-the-Loop 核心，利用 interrupt + Command 实现断点续跑）──
    async def approval_gate(
        state: SoftwareChangeState,
    ) -> Command[Literal["coding_agent", "finalize"]]:
        """
        人工审批门 —— human-in-the-loop 的核心。

        这里调用 `interrupt(payload)`：
        - 第一次执行到此处，图会暂停，checkpoint 被写入 Postgres；
        - 前端收到 approval.requested 事件，展示计划给用户；
        - 用户点"批准/拒绝"后，Worker 用 Command(resume=...) 恢复执行。

        `require_approval=False` 时跳过人工，直接自动批准（演示/测试用）。
        """
        # 取出经过校验的修改计划
        plan = state.get("implementation_plan", {})
        # 组装面向审批前端展示的载荷（只含摘要与文件变更清单，轻量易读）
        payload = {
            "run_id": state.get("run_id"),
            "summary": plan.get("summary", ""),
            "changes": plan.get("changes", []),
            "question": "是否批准以上修改计划？",
        }

        # 分支 1：生产默认模式，需要人工审批
        if services.require_approval:
            # 先发事件通知前端弹出审批卡片
            await _emit(services, "approval.requested", payload)
            # 核心机制：首次运行到此会抛出 GraphInterrupt 挂起整个图并将 State 持久化到 Postgres Checkpointer；
            # 当用户点击批准/拒绝、Worker 以 Command(resume=decision) 恢复后，本节点重跑，此时 interrupt() 直接返回 decision
            raw_decision = interrupt(payload)
        else:
            # 分支 2：测试或演示模式关闭人工审批，直接构造自动放行决策
            raw_decision = {"approved": True, "reason": "auto_approved"}

        # 宽容解析恢复值：兼容 dict 格式（{"approved": True, "reason": ...}）和简写布尔值
        decision = (
            raw_decision if isinstance(raw_decision, dict) else {"approved": bool(raw_decision)}
        )
        # 提取最终是否批准的布尔结论
        approved = bool(decision.get("approved"))

        # 上报审批决策事件，审计记录谁/为什么批准或拒绝了该计划
        await _emit(
            services,
            "approval.decided",
            {"approved": approved, "reason": decision.get("reason", "")},
        )

        # 批准分支：使用 Command 同时更新状态并动态跳转到 coding_agent 开始写代码
        if approved:
            return Command(
                goto="coding_agent",
                update={"plan_approved": True, "approval_decision": decision, "status": "running"},
            )
        # 拒绝分支：直接跳转到 finalize 终止任务，并把用户的拒绝理由写入 error_message
        return Command(
            goto="finalize",
            update={
                "plan_approved": False,
                "approval_decision": decision,
                "status": "failed",
                "error_message": f"计划未获批准：{decision.get('reason', '')}",
            },
        )

    # ── 节点 7：编码 Agent（唯一被授权写文件的核心执行节点，支持多轮 Repair Loop 修复）──
    async def coding_agent(state: SoftwareChangeState) -> dict[str, Any]:
        """
        编码阶段：在隔离工作区里真正改代码。

        提示词里强调"一次只改计划里的文件"并优先使用精准局部编辑（edit_file），
        在自动修复轮次中自动注入上一轮测试/审查失败反馈。
        """
        # 取出人工已批准的计划并序列化（截断至 4000 字）
        plan = state.get("implementation_plan", {})
        plan_text = json.dumps(plan, ensure_ascii=False)[:4000]
        # 构造自动修复闭环反馈块：首轮编码为空串；第 2+ 轮自动注入 pytest 报错、review 意见与已有 git diff
        repair_feedback = _repair_feedback_block(state)
        # 读取当前已进入编码节点的轮次（0 代表首次编码，>0 代表测试/审查失败后的修复轮次）
        repair_count = int(state.get("repair_count", 0))

        # 提取已批准计划中所有携带 path 的有效文件变更项
        planned_changes = [
            c for c in (plan.get("changes") or []) if isinstance(c, dict) and c.get("path")
        ]
        # 按规范化相对路径保序去重，统计本次计划实际涉及的独立文件个数
        unique_planned_paths = list(
            dict.fromkeys(_normalize_rel_path(str(c["path"])) for c in planned_changes)
        )
        # 默认空摘要（单文件或修复轮次不启用多智能体编排）
        multiagent_summary: dict[str, Any] = {}

        # 满足以下全部条件时启用受控并行 Multi-Agent DAG：
        # 1) 服务配置开启 enable_parallel_multiagent；2) 首轮编码（repair_count == 0）；3) 涉及 >= 2 个独立文件
        if (
            services.enable_parallel_multiagent
            and repair_count == 0
            and len(unique_planned_paths) >= 2
        ):
            # ── 多文件受控并行路径（接入 repoforge_core.multiagent）──
            # 1) 由 Coordinator 将多文件变更编译为无环 GraphFragment，强制校验角色、写权限与 BudgetReservation
            # 2) 由 ParallelDAGExecutor 按拓扑波次并发调度，并执行权限单调衰减（父权限 ∩ 角色权限）
            from repoforge_core.multiagent import (
                Coordinator,
                ParallelDAGExecutor,
                PermissionScope,
                SubTaskExecutionContext,
                build_coding_decomposition,
                default_role_specs,
            )

            # 实例化顶层协调者，注入默认 6 类角色配置（含 CODING_AGENT.max_concurrency=2）
            coordinator = Coordinator(role_specs=default_role_specs())
            # 将人工已批准的多文件变更清单拆解为按文件隔离的 SubTaskSpec 集合（支持 depends_on 跨文件依赖）
            decomp = build_coding_decomposition(
                goal=state.get("objective", ""),
                changes=planned_changes,
                root_budget=services.multiagent_root_budget,
                synthesis_reserve=services.multiagent_synthesis_reserve,
            )
            # 构造父 Run 授予编码阶段的权限天花板（原生 coding 工具 + 本次 Run 绑定的 MCP 工具）
            parent_tools = frozenset(
                (*_profile("coding_agent").allowed_tools, *services.mcp_tool_names)
            )
            parent_perms = PermissionScope(tools=parent_tools, write_allowed=True)
            # 编译前执行 DAG 无环检测、角色合法性、写权限校验与层级预算预留（先锁定 synthesis_reserve）
            fragment = coordinator.validate_and_compile(
                decomp,
                root_budget=services.multiagent_root_budget,
                parent_permissions=parent_perms,
                synthesis_reserve=services.multiagent_synthesis_reserve,
            )
            # 发射 DAG 编译成功事件，记录子任务数、内容哈希与预算账本初始快照
            await _emit(
                services,
                "multiagent.dag_compiled",
                {
                    "node": "coding_agent",
                    "subtasks": len(fragment.tasks),
                    "fragment_hash": fragment.content_hash,
                    "budget": fragment.budget_ledger.to_dict() if fragment.budget_ledger else {},
                },
            )

            async def _run_subtask(ctx: SubTaskExecutionContext) -> dict[str, Any]:
                """受权限单调衰减与子任务预留预算约束的单个编码子任务执行器。"""
                # 若当前子任务存在前置依赖（如测试文件依赖业务文件），注入上游精简摘要作为上下文
                dep_note = (
                    f"\n前置依赖已完成结果：{json.dumps(ctx.dependency_outputs, ensure_ascii=False)[:1000]}\n"
                    if ctx.dependency_outputs
                    else ""
                )
                # 组装专属单文件子任务提示词（L2 硬规则与检索代码片段由 ContextEngine 统一分层注入）
                sub_objective = (
                    f"全局任务目标：{state.get('objective')}\n\n"
                    f"你的专属并行子任务（{ctx.task.client_id}）：\n{ctx.task.objective}\n"
                    f"{dep_note}\n"
                    "修改规范：\n"
                    "1. 修改已有文件优先使用 workspace.edit_file，新建或极小文件可用 workspace.write_file；\n"
                    "2. 只能修改你负责的这一个文件，绝对禁止触碰其他子任务负责的文件！"
                )
                # 权限单调衰减：子 Agent 工具白名单严格收窄为父权限与角色权限的交集
                attenuated_tools = tuple(sorted(ctx.effective_permissions.result.tools))
                # 在独立 AgentHarness 中执行子任务，并硬性注入收窄后的工具白名单与专属 Token 预算上限
                sub_res = await _run_agent(
                    services,
                    state,
                    "coding_agent",
                    sub_objective,
                    allow_write=ctx.effective_permissions.allows_write(),
                    node_key=f"coding_subtask:{ctx.task.client_id}",
                    allowed_tools_override=attenuated_tools,
                    max_model_tokens=ctx.token_budget,
                )
                # 返回标准执行回执，供 ParallelDAGExecutor 扣减 BudgetReservation 并汇总结果
                return {
                    "ok": bool(sub_res.get("success")),
                    "summary": str(sub_res.get("text") or "")[:400],
                    "tokens_used": int((sub_res.get("usage") or {}).get("tokens_used", 0) or 0),
                }

            # 实例化并行 DAG 执行器，注入协调者、父权限天花板与事件透传回调
            dag_executor = ParallelDAGExecutor(
                coordinator=coordinator,
                parent_permissions=parent_perms,
                emit=lambda et, pl: _emit(services, et, pl),
            )
            # 按拓扑波次与角色信号量并发执行全部编码子任务，拿到最终审计汇总
            coord_result = await dag_executor.execute(fragment, _run_subtask)
            # 整理可序列化的多智能体执行摘要，写入 State 并在审计日志中留档
            multiagent_summary = {
                "enabled": True,
                "fragment_hash": fragment.content_hash,
                "completed": coord_result.completed,
                "uncompleted": coord_result.uncompleted,
                "budget_summary": coord_result.budget_summary,
            }
            # 发射多智能体 DAG 完工事件
            await _emit(services, "multiagent.dag_completed", multiagent_summary)
            # 组装与单 Coder 路径同构的 result 字典，无缝衔接下游 git diff 事实采集
            result = {
                "success": len(coord_result.uncompleted) == 0 and len(coord_result.completed) > 0,
                "text": (
                    f"多智能体受控并行编码完成：{len(coord_result.completed)}/{len(fragment.tasks)} 个子任务成功 "
                    f"（波次={coord_result.budget_summary.get('waves', 1)}）"
                ),
            }
        else:
            # ── 单文件 / 修复轮次标准编码路径（零多智能体编排开销；L2 规则与检索片段由 ContextEngine 注入）──
            objective = (
                f"任务目标：{state.get('objective')}\n\n"
                f"{repair_feedback}"
                f"已批准的计划：{plan_text}\n\n"
                "修改规范：\n"
                "1. 修改已有文件优先使用 workspace.edit_file 做精准局部替换（先 read_file 核对原文）；\n"
                "2. 仅新建文件或极小文件使用 workspace.write_file，也可用 workspace.apply_patch；\n"
                "3. 不要修改计划之外的文件。改完后用一句话总结你做了什么。"
            )
            # 关键权限切换：审批已通过，传入 allow_write=True 启用 sandboxed_after_approval() 写策略
            result = await _run_agent(
                services, state, "coding_agent", objective, allow_write=True, node_key="coding_agent"
            )

        # 用 git 事实说话（绝不轻信模型口头声称“我改了 XXX”）：
        # 由系统确定性调用底层工具获取真实变更文件清单与完整 git diff（限制上限 100KB 防止 State 爆炸）
        changes = await _tool(services, "workspace.list_changes", {})
        diff = await _tool(services, "repository.get_diff", {"max_bytes": 100_000})

        # 汇总本轮编码的客观产物快照
        summary = {
            "files_modified": [c.get("path") for c in changes.get("changes", [])],
            "diff": diff.get("diff", ""),
            "summary": result["text"][:1000],  # 保留模型一句话总结（截断 1000 字）
            "agent_success": result["success"],
        }
        if multiagent_summary:
            summary["multiagent"] = multiagent_summary
        # 发射 patch 产物创建事件，便于前端刷新 Diff 预览面板
        await _emit(
            services,
            "artifact.created",
            {
                "node": "coding_agent",
                "artifact_type": "patch",
                "files": len(summary["files_modified"]),
                "diff_bytes": len(summary["diff"]),
            },
        )
        # 每次进入编码都算一轮"修复尝试"：第 1 次是初次实现，
        # 之后的都是因为测试/审查没过而重来。有计数才能防止死循环。
        return {
            "code_changes": summary,
            "multiagent_summary": multiagent_summary,
            "repair_count": repair_count + 1,
        }

    # ── 节点 8：测试验证节点（系统亲自跑测试拿客观事实 + 失败时才唤起 LLM 做根因分析）──
    async def test_agent(state: SoftwareChangeState) -> dict[str, Any]:
        """
        测试阶段：先跑测试命令，失败时再让 Agent 分析原因。

        为什么不直接让 Agent 自己跑？
        因为"跑没跑"和"跑成没成"必须是可验证的事实，不能靠模型自述。
        这里由系统亲自执行，Agent 只负责解释失败原因。
        """
        # 由系统代码确定性触发隔离工作区测试命令（避免模型伪造测试通过或跳过用例）
        outcome = await _tool(
            services, "workspace.run_tests", {"command_profile": services.test_profile}
        )

        # 分支 1：工具本身调用出错（如沙箱超时、测试命令不存在）
        if "error" in outcome:
            test_result = {"passed": False, "error": outcome["error"], "failures": []}
        else:
            # 分支 2：命令正常执行完毕，提取进程退出码（缺省按失败 1 处理）
            exit_code = int(outcome.get("exit_code", 1))
            # pytest: 5 = 没有收集到测试。视作"通过但无测试"，避免误判为失败。
            no_tests = exit_code == 5
            # 仅退出码 0（全通过）或 5（无测试可跑）视为通过
            passed = exit_code == 0 or no_tests
            # 组装精简测试报告：stdout/stderr 仅截取末尾（断言失败栈通常打印在输出尾部），控制 State 体积
            test_result = {
                "passed": passed,
                "exit_code": exit_code,
                "no_tests_collected": no_tests,
                "stdout_tail": (outcome.get("stdout") or "")[-1500:],
                "stderr_tail": (outcome.get("stderr") or "")[-800:],
            }

        # 失败时才调用 TEST_AGENT 分析根因（测试通过时零 LLM 调用，省钱提速；分析结果会喂给下一轮修复或动态 Re-plan）
        if not test_result["passed"]:
            stdout_tail = test_result.get("stdout_tail", "")
            stderr_tail = test_result.get("stderr_tail", "")
            # 运行 test_agent 解析失败日志，输出 suspected_files（用于判断是否触发动态 Re-plan）和 suggested_fix
            analysis = await _run_agent(
                services,
                state,
                "test_agent",
                "测试失败，请分析原因并给出修复建议。输出 JSON："
                '{"failure_analysis": "...", "suspected_files": [...], '
                '"suggested_fix": "..."}\n\n'
                f"测试输出：\n{stdout_tail}\n{stderr_tail}",
                allow_write=True,
                node_key="test_agent",
            )
            # 将结构化分析挂入 test_result，供 should_trigger_replan 和 _repair_feedback_block 消费
            test_result["analysis"] = analysis["output"]

        # 上报测试节点完成事件（携带是否通过与是否无测试标记）
        await _emit(
            services,
            "node.completed",
            {
                "node": "test_agent",
                "passed": test_result["passed"],
                "no_tests": test_result.get("no_tests_collected", False),
            },
        )
        return {"test_result": test_result}

    # ── 节点 9：代码审查节点（三道确定性硬规则守卫 + LLM 语义 Code Review）──
    async def review_agent(state: SoftwareChangeState) -> dict[str, Any]:
        """
        审查阶段：检查 diff 的正确性与安全性。

        先做确定性检查（有没有改东西、有没有泄漏密钥），
        再让 REVIEW_AGENT 做语义审查。
        """
        # 提取编码阶段记录的真实 git diff 和修改文件清单（过滤运行时缓存噪声文件）
        diff = (state.get("code_changes") or {}).get("diff", "")
        files_modified = list((state.get("code_changes") or {}).get("files_modified") or [])
        effective_files = [
            _normalize_rel_path(str(f))
            for f in files_modified
            if f and not _is_runtime_noise_path(_normalize_rel_path(str(f)))
        ]
        # 兼容纯新建文件（untracked file）：`git diff` 默认不含未跟踪新文件，
        # 若 diff 为空但工作区确实有新建有效文件，则读取新文件内容拼接审查预览，既避免误杀又纳入密钥扫描
        new_files_preview = ""
        repo_root = _resolve_repo_root(services)
        if not diff.strip() and effective_files and repo_root is not None:
            snippets: list[str] = []
            for rel in effective_files[:8]:
                fpath = (repo_root / rel).resolve()
                try:
                    fpath.relative_to(repo_root.resolve())
                    if fpath.is_file():
                        body = fpath.read_text(encoding="utf-8", errors="replace")[:2000]
                        snippets.append(f"+++ new file: {rel}\n{body}")
                except (ValueError, OSError):
                    continue
            new_files_preview = "\n\n".join(snippets)

        review_payload = diff if diff.strip() else new_files_preview
        # 收集确定性硬规则命中的问题列表（只要非空，无论 LLM 怎么说都一票否决）
        concerns: list[str] = []

        # 硬规则 1：空变更拦截（只有既无 diff 又无任何有效改动/新建文件时才判空变更，避免误杀纯新建文件任务）
        if not diff.strip() and not effective_files:
            concerns.append("没有任何代码变更，无法完成修复")
        # 硬规则 2：保守密钥扫描拦截（同时覆盖 git diff 与新建文件正文，防止把 API Key / 私钥硬编码进代码库）
        if _contains_secret(review_payload):
            concerns.append("diff 中疑似包含密钥/凭证")

        # 硬规则 3：确定性 Plan Scope Drift 守卫：实际改动文件必须落在人工已批准计划白名单内
        drift_files = check_plan_scope_drift(state.get("implementation_plan") or {}, files_modified)
        if drift_files:
            concerns.append(
                f"越界修改（Plan Scope Drift）：修改了未在已批准计划中声明的文件 {drift_files}"
            )

        # 在硬规则之外，再请 review_agent（只读模式）做语义级代码审查（L2 规则由 ContextEngine 放静态 system 层）
        reviewed = await _run_agent(
            services,
            state,
            "review_agent",
            "请审查以下代码变更，关注：是否实现计划、是否有明显 bug、是否引入安全风险。\n"
            '输出 JSON：{"approved": true/false, "concerns": ["..."]}\n\n'
            f"```diff\n{review_payload[:8000]}\n```",
            node_key="review_agent",
            include_knowledge=False,
        )

        # 合并裁决（一票否决制）：必须“零确定性硬规则违规”且“语义审查也批准”，最终才算 approved=True
        review = {
            "approved": not concerns and bool(reviewed["output"].get("approved", not concerns)),
            # 合并确定性问题清单与模型审查意见，打回 coding_agent 时会一并喂给模型修复
            "concerns": concerns + list(reviewed["output"].get("concerns") or []),
            "summary": reviewed["text"][:800],
        }
        # 上报审查节点完成事件
        await _emit(
            services,
            "node.completed",
            {
                "node": "review_agent",
                "approved": review["approved"],
                "concerns": review["concerns"][:5],
            },
        )
        return {"review_result": review}

    # ── 节点 10：结果终审验证器（四层综合门禁，决定本次 Run 能否宣称成功）──
    async def result_verifier(state: SoftwareChangeState) -> dict[str, Any]:
        """
        结果验证：四层检查（确定性/策略/证据/语义），产出最终 verdict。

        只有 verdict=pass，Run 才允许变成 SUCCEEDED。
        """
        # 打包全流程产生的客观证据材料，统一交给独立验证器 ResultVerifier 审计
        # 关键：必须显式传递真实 `modified_files` 列表，确保 ResultVerifier 的 `no_forbidden_paths`
        # 安全红线检查（.env / .git/ / 私钥）拿到真实路径而非退化为占位符 `["<diff>"]`！
        code_changes = state.get("code_changes") or {}
        artifacts = {
            "diff": code_changes.get("diff"),
            "modified_files": list(code_changes.get("files_modified") or []),
            "test_report": state.get("test_result") or {},
            "review_report": state.get("review_result") or {},
            "plan": state.get("implementation_plan") or {},
        }
        # 执行四层验证，产出包含 verdict（pass/fail/...）、置信度、检查明细和修复建议的结构化报告
        report = await ResultVerifier().verify(
            acceptance_criteria=state.get("objective", ""), artifacts=artifacts
        )
        # 严格判定：只有枚举值为 "pass" 才算验证通过
        passed = report.verdict.value == "pass"
        # 将领域报告对象转换为纯字典结构存入 State
        verification = {
            "verdict": report.verdict.value,
            "confidence": report.confidence,
            "checks": [
                {"name": c.name, "passed": c.passed, "detail": c.detail} for c in report.checks
            ],
            "repair_instructions": report.repair_instructions,
        }
        # 上报终审验证结论事件
        await _emit(
            services, "node.completed", {"node": "result_verifier", "verdict": report.verdict.value}
        )
        return {"verification_passed": passed, "verification_report": verification}

    # ── 节点 11：终态收尾节点（定案最终状态 + 生成可读失败原因 + 成功经验沉淀入 L4 记忆）──
    async def finalize(state: SoftwareChangeState) -> dict[str, Any]:
        """
        收尾：根据前面各阶段的事实决定最终状态。

        注意"失败也要说清楚为什么失败"——
        前端要展示的是可理解的原因，不是一句 "failed"。
        """
        # 读取终审验证报告
        verification = state.get("verification_report") or {}
        # 综合判定最终成败：必须通过终审验证且中途没有被置为 failed（例如校验空目标或审批被拒）
        passed = bool(state.get("verification_passed")) and state.get("status") != "failed"
        # 优先沿用上游节点已写入的具体错误信息（如“计划未获批准：xxx”）
        error = state.get("error_message", "")

        # 若失败但尚未生成可读错误文案，则从验证报告中提炼 verdict 与首条修复提示拼装清楚原因
        if not passed and not error:
            verdict = verification.get("verdict", "fail")
            hints = verification.get("repair_instructions") or []
            error = f"验证未通过（verdict={verdict}）" + (f"：{hints[0]}" if hints else "")

        # ── 记忆写入：成功后沉淀一条可复用经验 ──────────────
        # 只有任务真正通过验证，才把经验写进长期记忆——失败的 Run
        # 不应该被当作"经验"记住。写入失败也不影响 Run 的最终状态。
        if passed:
            await _promote_experience(services, state)

        # 返回图的最终终态（completed / failed）与清理后的 error_message
        return {
            "status": "completed" if passed else "failed",
            "error_message": "" if passed else error,
        }

    # 返回全部节点函数的名称映射表，供 build_software_change_graph 批量注册到 StateGraph
    return {
        "validate_input": validate_input,
        "retrieve_context": retrieve_context,
        "complexity_router": complexity_router,
        "fast_plan": fast_plan,
        "research_agent": research_agent,
        "plan_agent": plan_agent,
        "plan_verifier": plan_verifier,
        "approval_gate": approval_gate,
        "coding_agent": coding_agent,
        "test_agent": test_agent,
        "review_agent": review_agent,
        "result_verifier": result_verifier,
        "finalize": finalize,
    }


# ═════════════════════════════════════════════════════════════════
# 1. 条件路由函数（决定状态机在分支节点的下一步走向）
# ═════════════════════════════════════════════════════════════════


# 输入校验后的路由：利用 Literal 严格约束返回值只能是这两个节点名之一（编译期防拼写错误）
def route_after_validate(state: SoftwareChangeState) -> Literal["retrieve_context", "finalize"]:
    """输入校验后：失败直接结束，成功去检索。"""
    # 若校验节点把状态设为了 failed（例如任务目标为空），直接跳到 finalize 收尾；否则进入检索阶段
    return "finalize" if state.get("status") == "failed" else "retrieve_context"


# 复杂度路由器后的分支路由：简单明确单文件改动走 Fast Path（fast_plan），中大型需求走完整研发链路（research_agent）
def route_after_complexity(
    state: SoftwareChangeState,
) -> Literal["fast_plan", "research_agent"]:
    """复杂度路由：fast 跳过调研与规划两轮 LLM，full 进入完整研究规划链路。"""
    return "fast_plan" if state.get("execution_path") == "fast" else "research_agent"


# 计划确定性校验后的路由：决定是去审批，还是打回给 plan_agent 重写计划
def route_after_plan_verify(state: SoftwareChangeState) -> Literal["approval_gate", "plan_agent"]:
    """
    计划校验后：有效去审批，无效回炉重做。
    最多重做 2 次（plan_attempt<3），否则会陷入"永远生成不出合格计划"的死循环。
    """
    # 如果计划合法（包含至少一个有效文件路径），直接进入人工审批门
    if state.get("plan_valid"):
        return "approval_gate"
    # 熔断机制：如果已经尝试生成了 3 次计划（初版 + 2 次重做）仍然不合法，
    # 不再死循环重试，而是强制推给 approval_gate，由人类在审批界面看到残次计划并手动拒绝/干预
    if int(state.get("plan_attempt", 0)) >= 3:
        return "approval_gate"  # 让审批门把问题暴露给人，而不是无限重试
    # 还有重试额度，打回 plan_agent 重新生成
    return "plan_agent"


# 单元测试执行后的路由：四岔路口（去代码审查 / 动态重规划 / 放弃重试去生成失败报告 / 回炉改代码）
def route_after_test(
    state: SoftwareChangeState,
) -> Literal["review_agent", "coding_agent", "plan_agent", "result_verifier"]:
    """
    测试后路由：
    1. 测试通过 → review_agent；
    2. 测试失败且根因指向计划外文件（且 replan_count < 1）→ 动态重规划 plan_agent；
    3. 测试失败且还有修复额度 → coding_agent；
    4. 额度用完 → result_verifier 生成结构化失败报告。
    """
    # 分支 1：客观测试通过，流转到下一关 review_agent 做 diff 安全性与语义审查
    if (state.get("test_result") or {}).get("passed"):
        return "review_agent"
    # 分支 2：测试失败且失败分析指出故障文件不在当前已批准计划范围内（且未超 1 次重规划上限），
    # 路由回 plan_agent 扩充计划并重新走人工审批，兼顾“不越界修改”与“自愈能力”
    if should_trigger_replan(state):
        return "plan_agent"
    # 分支 3：编码修复次数已达硬上限（>= 2 次），熔断退出 Repair Loop，交给 result_verifier 出具结构化失败报告
    if int(state.get("repair_count", 0)) >= 2:
        return "result_verifier"
    # 分支 4：仍有修复额度且根因在计划范围内，携带测试报错反馈打回 coding_agent 定点修复
    return "coding_agent"


# 代码审查后的路由：决定是进入最终验证，还是打回重新写代码
def route_after_review(
    state: SoftwareChangeState,
) -> Literal["result_verifier", "coding_agent"]:
    """审查后：通过→验证；不通过且还有额度→回编码；额度用完→进验证器出报告。"""
    # 1. 审查通过（无密钥泄漏且语义审查 approved）：进入 result_verifier 做最终四层裁决
    if (state.get("review_result") or {}).get("approved"):
        return "result_verifier"
    # 2. 审查未通过，但编码尝试已达上限（>= 2 次）：同样跳到 result_verifier 出具失败报告
    if int(state.get("repair_count", 0)) >= 2:
        return "result_verifier"
    # 3. 审查未通过且还有额度：携带审查意见（concerns）打回 coding_agent 修改
    return "coding_agent"


# 综合验证器后的路由：无条件前往收尾节点
def route_after_verify(state: SoftwareChangeState) -> Literal["finalize"]:
    """验证后：直接收尾。（文档字符串略）"""
    # 无论验证结论是 pass 还是 fail，都不再触发回环，直接交由 finalize 定案并沉淀记忆
    return "finalize"


# ═════════════════════════════════════════════════════════════════
# 2. 图构建（将孤立的节点与路由装配成完整的状态机拓扑图）
# ═════════════════════════════════════════════════════════════════


# 构建自适应的“软件变更”状态图（返回未编译的 StateGraph 构建器）
def build_software_change_graph(services: GraphServices) -> StateGraph:
    """构建"软件变更"工作流（13 个注册节点：complexity_router 分流 Fast Path / Full Path + 审批门 + 多文件并行编码）。"""
    # 1. 调用工厂函数，获取绑定了 services 闭包的全部 13 个节点函数字典（原有 11 个研发节点 + complexity_router + fast_plan）
    nodes = _make_software_change_nodes(services)

    # 2. 实例化 LangGraph 的 StateGraph，指定状态结构类型为 SoftwareChangeState
    builder = StateGraph(SoftwareChangeState)
    # 3. 遍历字典，将所有节点批量注册到图中
    for name, fn in nodes.items():
        builder.add_node(name, fn)

    # ── 4. 编排主链路与条件分支边 ──────────────────────────
    # 入口点：从图起点 START 指向第一个节点 validate_input
    builder.add_edge(START, "validate_input")

    # 条件边 1：校验输入后，根据 route_after_validate 的返回值决定去检索还是直接收尾
    builder.add_conditional_edges(
        "validate_input",
        route_after_validate,
        {"retrieve_context": "retrieve_context", "finalize": "finalize"},
    )

    # 检索上下文后先经过零成本复杂度路由器，分流至轻量 Fast Path 或完整 11 节点 Full Path
    builder.add_edge("retrieve_context", "complexity_router")
    builder.add_conditional_edges(
        "complexity_router",
        route_after_complexity,
        {"fast_plan": "fast_plan", "research_agent": "research_agent"},
    )
    # Fast Path：合成单文件计划后直接进入确定性计划校验（跳过 research_agent + plan_agent）
    builder.add_edge("fast_plan", "plan_verifier")
    # Full Path：完整调研 -> 架构规划 -> 确定性计划校验
    builder.add_edge("research_agent", "plan_agent")
    builder.add_edge("plan_agent", "plan_verifier")

    # 条件边 2：计划校验后，合法则进审批门（approval_gate），不合法则回环到 plan_agent 重写
    builder.add_conditional_edges(
        "plan_verifier",
        route_after_plan_verify,
        {"approval_gate": "approval_gate", "plan_agent": "plan_agent"},
    )

    # 【关键架构细节】：为什么这里看不到从 approval_gate 出发的 add_edge？
    # 因为 approval_gate 节点内部直接返回了 `Command(goto="coding_agent" | "finalize")`！
    # 在 LangGraph 中，Command 已经内置了动态路由指令。如果此处再画一条静态边
    # `add_edge("approval_gate", "coding_agent")`，LangGraph 会并发执行这两条路径，
    # 导致即便人类点击了“拒绝计划”，coding_agent 依然会被触发并强行修改代码！

    # 固定边：编码完成后，必然进入单元测试节点
    builder.add_edge("coding_agent", "test_agent")

    # 条件边 3：测试完成后，根据结果和重试次数，路由至审查、回炉编码或最终验证
    builder.add_conditional_edges(
        "test_agent",
        route_after_test,
        {
            "review_agent": "review_agent",
            "coding_agent": "coding_agent",
            "plan_agent": "plan_agent",
            "result_verifier": "result_verifier",
        },
    )

    # 条件边 4：代码审查后，通过或耗尽额度则去最终验证，否则打回 coding_agent
    builder.add_conditional_edges(
        "review_agent",
        route_after_review,
        {
            "result_verifier": "result_verifier",
            "coding_agent": "coding_agent",
        },
    )

    # 条件边 5：最终验证后统一前往 finalize
    builder.add_conditional_edges(
        "result_verifier",
        route_after_verify,
        {"finalize": "finalize"},
    )

    # 终点边：finalize 执行完毕后，流向图终点 END，结束整个 Run
    builder.add_edge("finalize", END)

    # 返回装配好的图构建器
    return builder


# 构建轻量级的“代码问答（Q&A）”工作流（仅包含 3 个只读节点，直来直去无循环）
def build_code_question_graph(services: GraphServices) -> StateGraph:
    """构建"代码问答"工作流（只读，不改代码）。流程：校验 → 检索 → 回答 → 结束"""
    registry = services.tool_registry
    # 1. 临时定义一个只读问答 Agent 角色档案，严格限制只能使用 4 个代码查询类工具，最多迭代 8 轮
    read_only_profile = AgentProfile(
        key="qa_agent",
        version=1,
        purpose="基于仓库代码回答问题，必须给出文件与行号引用",
        model_policy="quality",
        allowed_tools=(
            "repository.search_code",
            "repository.read_file",
            "repository.get_symbol",
            "repository.get_structure",
        ),
        max_iterations=8,
    )
    # 2. 将这个临时角色动态注册进全局 AGENT_PROFILES 字典中，确保后续 _run_agent("_profile") 能查到它
    from repoforge_core.agents import profiles as _profiles

    _profiles.AGENT_PROFILES.setdefault("qa_agent", read_only_profile)

    # 3. 定义问答内部节点 1：校验问题非空
    async def validate(state: CodeQuestionState) -> dict[str, Any]:
        # 去除首尾空白后检查用户问题是否为空，空问题直接标记 failed 并短路结束
        if not (state.get("objective") or "").strip():
            return {"status": "failed", "error_message": "问题不能为空"}
        # 校验通过，将状态更新为 running
        return {"status": "running"}

    # 4. 定义问答内部节点 2：调用检索引擎召回前 8 条最相关的代码片段，并加载 L2 仓库规则
    async def retrieve(state: CodeQuestionState) -> dict[str, Any]:
        # 初始化代码检索命中列表
        hits: list[dict[str, Any]] = []
        # 仅当注入了检索引擎且绑定了 repository_id 时执行混合检索
        if services.retrieval is not None and services.repository_id:
            try:
                # 延迟导入检索请求数据类
                from repoforge_core.retrieval.engine import RetrievalRequest

                # 调用检索引擎召回与问题最相关的 top_k=8 代码块
                results = await services.retrieval.search(
                    RetrievalRequest(
                        query=state.get("objective", ""),
                        repository_id=UUID(services.repository_id),
                        top_k=8,
                    )
                )
                # 转换为可序列化字典列表存入状态
                hits = [hit.to_dict() for hit in results]
            except Exception:  # noqa: BLE001
                hits = []  # 检索报错则静默降级为空列表
        # 初始化 L2 声明式仓库规则列表
        repo_rules: list[dict[str, Any]] = []
        # 探测隔离工作区根目录
        repo_root = _resolve_repo_root(services)
        # 若仓库目录存在，则结合本次命中的文件路径加载全局与路径匹配的声明式规则
        if repo_root is not None:
            from repoforge_core.memory.rules import load_declarative_rules

            # 提取检索命中的文件路径列表，用于触发 .repoforge/rules/*.md 中的路径级规则
            active_paths = [str(h.get("file_path") or "") for h in hits if h.get("file_path")]
            repo_rules = load_declarative_rules(
                repo_root, active_paths=active_paths
            ).to_state_list()
        # 返回增量状态：代码片段与仓库规则，供后续 answer 节点注入 Prompt
        return {"context_hits": hits, "repo_rules": repo_rules}

    # 5. 定义问答内部节点 3：运行 qa_agent 生成带文件行号引用的回答（L2 规则与检索代码经 ContextEngine 隔离注入）
    async def answer(state: CodeQuestionState) -> dict[str, Any]:
        objective = (
            f"问题：{state.get('objective')}\n\n"
            "请只依据上方检索到的代码事实回答（如证据不足可主动调用 repository.search_code / read_file）；"
            "每个结论都要标注 文件:行号。"
        )
        # 复用 _run_agent 执行问答。
        # 注：因为 _run_agent 的类型签名声明了 state: SoftwareChangeState，而此处传入的是 CodeQuestionState，
        # 所以加了 `# type: ignore[arg-type]` 让静态类型检查器放行。
        result = await _run_agent(
            services,
            state,
            "qa_agent",
            objective,
            node_key="answer",  # type: ignore[arg-type]
            include_knowledge=True,
        )
        # 提取回答文本，并将命中的前 8 个代码位置打包为 citations 列表供前端渲染跳转链接
        return {
            "answer": result["text"],
            "citations": [
                {"file": h.get("file_path"), "line": h.get("start_line")}
                for h in (state.get("context_hits") or [])[:8]
            ],
            "status": "completed" if result["success"] else "failed",
        }

    # 6. 装配问答状态图：START -> validate -> (失败则 END / 成功则 retrieve) -> answer -> END
    builder = StateGraph(CodeQuestionState)
    builder.add_node("validate", validate)
    builder.add_node("retrieve", retrieve)
    builder.add_node("answer", answer)
    builder.add_edge(START, "validate")
    # 直接使用匿名函数 lambda 作为轻量条件路由
    builder.add_conditional_edges(
        "validate",
        lambda s: END if s.get("status") == "failed" else "retrieve",
        {END: END, "retrieve": "retrieve"},
    )
    builder.add_edge("retrieve", "answer")
    builder.add_edge("answer", END)
    _ = registry  # 显式消费变量以消除 Linter 的 "unused variable" 警告，预留后续扩展
    return builder


# ═════════════════════════════════════════════════════════════════
# 3. 编译入口（将静态图拓扑转化为可执行、可持久化的 CompiledGraph）
# ═════════════════════════════════════════════════════════════════


# 编译软件变更图：注入 checkpointer（支持 interrupt 断点保存与跨进程恢复）
def compile_software_change_graph(services: GraphServices, checkpointer: Any = None) -> Any:
    """编译软件变更工作流。（文档字符串略）"""
    builder = build_software_change_graph(services)
    # 调用 .compile() 生成最终可调用的图实例（支持 .ainvoke / .astream）
    return builder.compile(checkpointer=checkpointer)


# 编译代码问答图
def compile_code_question_graph(services: GraphServices, checkpointer: Any = None) -> Any:
    """编译代码问答工作流。"""
    builder = build_code_question_graph(services)
    return builder.compile(checkpointer=checkpointer)


# 顶层工厂路由：根据外部传入的 task_type 字符串，自动分发并编译对应的工作流图
def compile_graph_for_task(
    services: GraphServices, task_type: str, checkpointer: Any = None
) -> Any:
    """按任务类型选择并编译对应的 Graph。"""
    if task_type == "code_question":
        return compile_code_question_graph(services, checkpointer)
    # 默认走完整的软件变更工作流（如 bugfix, feature, refactor 等）
    return compile_software_change_graph(services, checkpointer)


# ═════════════════════════════════════════════════════════════════
# 4. 辅助：密钥扫描（安全合规底线）
# ═════════════════════════════════════════════════════════════════

# 定义常见敏感凭证的特征前缀元组（常量命名全大写，下划线开头表示模块私有）
_SECRET_PATTERNS = (
    "sk-",  # OpenAI / Anthropic / DeepSeek 等 API Key 典型前缀
    "AKIA",  # AWS 长期访问密钥 ID (Access Key ID) 固定前缀
    "-----BEGIN PRIVATE KEY-----",  # PEM 格式非对称加密私钥文件头
    "ghp_",  # GitHub 个人访问令牌 (Personal Access Token) 前缀
    "xoxb-",  # Slack Bot Token 前缀
)


# 同步纯函数：检查传入的字符串（如 git diff）中是否包含上述任何一个敏感前缀
def _contains_secret(text: str) -> bool:
    """保守的密钥扫描（宁可误报，不可漏报）。（文档字符串略）"""
    # 使用生成器表达式配合 any()，一旦匹配到任意一个前缀立即短路返回 True
    return any(pattern in text for pattern in _SECRET_PATTERNS)
