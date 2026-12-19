"""
Agent Harness（Agent 执行治理外壳）────────────────────────────────

Harness 是所有单个 Agent 运行的统一入口与治理层，负责：
1. 上下文装配与窗口压缩（Context Compaction，防长程多轮爆 Token）
2. 多轮模型推理与 Tool Calling 协议严格对齐（assistant.tool_calls + tool.tool_call_id）
3. 策略拦截（PolicyEngine）、幂等去重（KEYED 工具）、死循环指纹熔断（连续 3 轮相同调用）
4. 多维预算账本（Token / 工具调用次数 / 墙钟时间 / 费用）与审计事件脱敏发射
"""

from __future__ import annotations  # 延迟类型注解求值

import hashlib  # 用于计算工具调用指纹与幂等键的 SHA-1 哈希
import json  # 用于工具参数规范化序列化与结果转文本
import time  # 用于统计单次工具调用耗时与墙钟时间
from collections.abc import Callable  # 取消检查回调的类型注解
from dataclasses import dataclass, field  # 数据类工具
from typing import Any, Protocol  # 泛型与协议接口
from uuid import UUID  # Run ID 与节点执行 ID 类型

from repoforge_core.agents.budget_ledger import BudgetLedger, BudgetLimits, BudgetStatus  # 预算账本
from repoforge_core.agents.loop import DEFAULT_REGISTRY, LoopPhase, LoopStrategyRegistry  # 七阶段模型与 Loop 策略注册表
from repoforge_core.agents.model_provider import (  # 统一模型协议与消息结构
    ChatModel,
    ModelMessage,
    ModelRequest,
    ModelResponse,
)
from repoforge_core.agents.profiles import AgentProfile  # Agent 角色配置档案
from repoforge_core.tools.policy import PolicyEngine  # 工具调用安全策略引擎
from repoforge_core.tools.registry import IdempotencyKind, ToolRegistry  # 工具规格注册表

# ═════════════════════════════════════════════════════════════════
# 请求与响应数据结构
# ═════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class AgentRequest:
    """一次 Agent 执行请求（不可变对象，防止执行过程中被意外篡改）。"""

    run_id: UUID  # 所属顶层 Run 的唯一 ID
    node_execution_id: UUID  # 当前图节点本次执行的唯一 ID
    objective: str  # 交给本 Agent 的具体任务提示词
    context_refs: tuple[str, ...] = ()  # 可选的外部上下文/产物引用列表
    allowed_tools: tuple[str, ...] = ()  # 本次执行允许暴露给模型的工具名白名单
    budget: dict[str, Any] = field(default_factory=dict)  # 本次执行的资源预算上限配置
    # 可选结构化上下文层（交由 ContextEngine 统一做静态缓存分层、XML 防注入隔离与预算裁剪）
    rules_context: str = ""  # 第 3 层：L2 声明式仓库硬规则（放稳定 system 前缀吃满 Prompt Cache）
    memory_chunks: tuple[Any, ...] = ()  # 第 5 层：L4 长期记忆 ContextChunk 列表（不可信数据）
    knowledge_chunks: tuple[Any, ...] = ()  # 第 6 层：检索代码/文档 ContextChunk 列表（不可信数据）


@dataclass(frozen=True)
class AgentResult:
    """Agent 执行完成后的统一返回结果。"""

    success: bool  # 是否正常完成（预算耗尽/死循环/取消/达最大迭代均返回 False）
    output: dict[str, Any]  # 输出内容（成功时含 content/usage/iterations，失败时含 reason）
    usage: dict[str, Any]  # 预算账本汇总（tokens_used / tool_calls_made 等）
    events: list[dict[str, Any]]  # 本次执行期间记录的所有治理与观测事件


# ═════════════════════════════════════════════════════════════════
# 外部依赖协议（依赖反转：Harness 不直接耦合文件/数据库/Redis）
# ═════════════════════════════════════════════════════════════════


class ToolExecutor(Protocol):
    """工具执行器协议：由外层注入绑定到隔离工作区的具体实现。"""

    async def __call__(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


@dataclass
class HarnessEvent:
    """Harness 运行期间发射的单条事件（最终写入 run_events 并推送 SSE）。"""

    event_type: str  # 事件类型名（如 agent.iteration / tool.completed / agent.context_compacted）
    payload: dict[str, Any]  # 事件载荷字典（需已做敏感信息脱敏）


class EventEmitter(Protocol):
    """事件发射器回调协议。"""

    async def __call__(self, event: HarnessEvent) -> None: ...


# ═════════════════════════════════════════════════════════════════
# Agent Harness 核心执行外壳
# ═════════════════════════════════════════════════════════════════


class AgentHarness:
    """所有专业 Agent（调研/规划/编码/测试/审查）共享的统一治理执行循环。"""

    def __init__(
        self,
        model: ChatModel,  # 底层对话模型（FakeChatModel 或 OpenAICompatibleChatModel）
        tool_registry: ToolRegistry | None = None,  # 工具规格注册表（含风险等级与幂等属性）
        policy_engine: PolicyEngine | None = None,  # 工具权限安全策略引擎
        max_context_tokens: int = 24_000,  # 上下文窗口压缩触发软阈值（估算 Token 数）
        recent_keep_messages: int = 4,  # 压缩时强制完整保留的尾部热点消息条数
        loop_registry: LoopStrategyRegistry | None = None,  # Loop 策略注册表（默认绑定全局 5 策略注册表）
    ) -> None:
        self.model = model  # 保存模型实例
        self.tool_registry = tool_registry or ToolRegistry()  # 未传则装载默认内置工具表
        self.policy_engine = policy_engine or PolicyEngine()  # 未传则使用最严格的默认只读策略
        self.max_context_tokens = max_context_tokens  # 保存上下文压缩阈值
        self.recent_keep_messages = recent_keep_messages  # 保存尾部保留条数
        self.loop_registry = loop_registry or DEFAULT_REGISTRY  # 接入 agents/loop.py 策略注册表

    async def execute(
        self,
        request: AgentRequest,  # 执行请求
        profile: AgentProfile,  # 角色配置档案（职责、最大迭代次数、模型策略等）
        tool_executor: ToolExecutor,  # 绑定到工作区的工具执行回调
        emit_event: EventEmitter | None = None,  # 可选事件发射回调
        cancel_check: Callable[[], bool] | None = None,  # 可选协作式取消检查回调
    ) -> AgentResult:
        """驱动单个 Agent 执行“思考 → 工具调用 → 观察”循环，直至完成或触发安全护栏。"""
        # ── 1. 初始化运行期状态与 Loop 策略 ──────────────────────
        events: list[dict[str, Any]] = []  # 收集本次执行产生的本地事件列表
        budget = self._build_budget(request, profile)  # 初始化多维资源预算账本
        messages = self._build_initial_messages(request, profile)  # 组装 [system, user] 初始对话
        # 接入 agents/loop.py：校验并解析 AgentProfile 声明的 Loop 策略（未知策略安全回退 react）
        strategy_name = (
            profile.strategy if self.loop_registry.get(profile.strategy) is not None else "react"
        )

        iteration = 0  # 当前已执行的思考-行动轮数
        max_iterations = profile.max_iterations  # 从角色档案读取最大迭代上限
        last_response: ModelResponse | None = None  # 保存最终无工具调用的回复

        # ── 2. 幂等键缓存与死循环检测状态 ───────────────────────
        executed_keyed: dict[str, str] = {}  # KEYED 工具缓存：幂等键 -> 上次执行结果 JSON
        last_fingerprint: str | None = None  # 上一轮工具调用集合的规范化 SHA-1 指纹
        repeated_fingerprint_count = 0  # 连续出现相同工具调用指纹的计数

        # ── 3. 主循环（ReAct / Tool-Calling Loop）────────────────
        while iteration < max_iterations:
            # 3.1 协作式取消检查：用户点取消后，在每轮边界优雅退出，不把工作区留在半截状态
            if cancel_check and cancel_check():
                return AgentResult(
                    success=False,
                    output={"reason": "cancelled"},
                    usage=budget.to_dict(),
                    events=events,
                )

            # 3.2 多维预算检查（Token / 工具数 / 时间 / 费用任一超限立刻熔断）
            if budget.check() == BudgetStatus.EXCEEDED:
                return AgentResult(
                    success=False,
                    output={"reason": "budget_exceeded", "usage": budget.to_dict()},
                    usage=budget.to_dict(),
                    events=events,
                )

            iteration += 1  # 进入新一轮迭代

            # 3.3 上下文窗口治理：超阈值时压缩早期冗长工具观测，保护 system/user 与工具配对
            context_limit = int(request.budget.get("max_context_tokens") or self.max_context_tokens)
            compaction = _compact_messages_if_needed(
                messages,
                max_context_tokens=context_limit,
                recent_keep=self.recent_keep_messages,
            )
            if compaction is not None:  # 确实发生了上下文压缩时发射可观测事件
                compaction_payload = {"iteration": iteration, **compaction}
                events.append(
                    {"event_type": "agent.context_compacted", "payload": compaction_payload}
                )
                await self._emit(emit_event, "agent.context_compacted", compaction_payload)

            # 3.4 调用底层模型进行一轮推理
            model_req = ModelRequest(
                messages=messages,  # 当前完整对话上下文
                tools=self._build_tools_for_model(request.allowed_tools),  # 白名单工具 JSON Schema
                params={"temperature": 0.3 if profile.model_policy == "quality" else 0.7},
            )
            response = await self.model.complete(model_req)  # 等待模型返回

            # 3.5 记录本轮 Token 用量并发射迭代事件（携带 Loop 策略名与七阶段观测标识）
            tokens = response.usage.get("total_tokens", 0)  # 取出本轮总 Token 消耗
            budget.record_token_usage(tokens)  # 记入预算账本
            iter_payload = {
                "iteration": iteration,
                "tokens_used": tokens,
                "has_tool_calls": bool(response.tool_calls),
                "strategy": strategy_name,
                "loop_phase": (
                    LoopPhase.ACT.value if response.tool_calls else LoopPhase.STOP_CONTINUE.value
                ),
            }
            events.append({"event_type": "agent.iteration", "payload": iter_payload})
            await self._emit(emit_event, "agent.iteration", iter_payload)

            # 3.6 终止条件：模型未请求任何工具调用 → 视为给出最终回复，跳出循环
            if not response.tool_calls:
                last_response = response
                break

            # 3.7 工具调用分支：先做死循环指纹检测
            if response.tool_calls:
                fingerprint = _tool_calls_fingerprint(response.tool_calls)  # 计算本轮调用稳定指纹
                if fingerprint == last_fingerprint:  # 与上一轮调用完全一致
                    repeated_fingerprint_count += 1
                else:  # 出现了新调用，重置连续计数
                    repeated_fingerprint_count = 0
                    last_fingerprint = fingerprint

                # 连续 3 轮发出完全相同的工具调用 → 判定陷入死循环，立即熔断省钱
                if repeated_fingerprint_count >= 3:
                    loop_payload = {"fingerprint": fingerprint, "iteration": iteration}
                    events.append({"event_type": "agent.loop_detected", "payload": loop_payload})
                    await self._emit(emit_event, "agent.loop_detected", loop_payload)
                    return AgentResult(
                        success=False,
                        output={
                            "reason": "loop_detected",
                            "fingerprint": fingerprint,
                            "iterations": iteration,
                        },
                        usage=budget.to_dict(),
                        events=events,
                    )

                # 严格遵守 OpenAI Tool Calling 规范：
                # 必须先把本轮带 tool_calls 的 assistant 消息写入上下文，后续每条 role="tool"
                # 通过 tool_call_id 与之配对，否则真实 OpenAI/DeepSeek/Qwen API 会直接报 HTTP 400。
                messages.append(
                    ModelMessage(
                        role="assistant",
                        content=response.content,
                        tool_calls=list(response.tool_calls),
                    )
                )

                # 逐个校验并执行本轮请求的每个工具调用
                for tool_call in response.tool_calls:
                    # 校验 A：模型生成的 JSON 参数畸形 → 把错误回传给模型让其下一轮自我修正
                    if tool_call.parse_error:
                        messages.append(
                            ModelMessage(
                                role="tool",
                                content=(
                                    f"Error: Invalid arguments for '{tool_call.name}': "
                                    f"{tool_call.parse_error}. Please provide a valid JSON object."
                                ),
                                name=tool_call.name,
                                tool_call_id=tool_call.id,
                            )
                        )
                        continue

                    # 校验 B：检查工具是否已注册（防止模型幻觉编造不存在的工具名）
                    spec = self.tool_registry.get(tool_call.name)
                    if spec is None:
                        messages.append(
                            ModelMessage(
                                role="tool",
                                content=f"Error: Unknown tool '{tool_call.name}'",
                                name=tool_call.name,
                                tool_call_id=tool_call.id,
                            )
                        )
                        continue

                    # 校验 C：PolicyEngine 安全安检（黑名单/敏感路径/网络隔离/风险等级）
                    policy_result = self.policy_engine.evaluate(
                        tool_call.name, spec.risk, tool_call.arguments
                    )
                    if policy_result.denied:  # 策略明确拒绝 → 反馈原因给模型，绝不执行
                        messages.append(
                            ModelMessage(
                                role="tool",
                                content=f"Error: Tool denied - {policy_result.reason}",
                                name=tool_call.name,
                                tool_call_id=tool_call.id,
                            )
                        )
                        continue

                    if policy_result.requires_approval:  # 当前策略要求人工审批但未获授权
                        approval_payload = {
                            "tool_name": tool_call.name,
                            "risk": spec.risk.value,
                            "reason": policy_result.reason,
                        }
                        events.append(
                            {"event_type": "approval.required", "payload": approval_payload}
                        )
                        await self._emit(emit_event, "approval.required", approval_payload)
                        messages.append(
                            ModelMessage(
                                role="tool",
                                content="Error: This operation requires human approval.",
                                name=tool_call.name,
                                tool_call_id=tool_call.id,
                            )
                        )
                        continue

                    # 校验 D：KEYED 工具幂等去重（防止写文件/打补丁等副作用操作被重复执行）
                    if spec.idempotency == IdempotencyKind.KEYED:
                        idem_key = _idempotency_key(tool_call.name, tool_call.arguments)
                        if idem_key in executed_keyed:  # 同名同参数已执行过，直接复用上次结果
                            idem_payload = {
                                "tool_name": tool_call.name,
                                "idempotency_key": idem_key,
                            }
                            events.append(
                                {"event_type": "tool.idempotent_skip", "payload": idem_payload}
                            )
                            await self._emit(emit_event, "tool.idempotent_skip", idem_payload)
                            messages.append(
                                ModelMessage(
                                    role="tool",
                                    content=executed_keyed[idem_key],
                                    name=tool_call.name,
                                    tool_call_id=tool_call.id,
                                )
                            )
                            continue

                    # 真正执行工具并统计耗时
                    budget.record_tool_call()  # 工具调用预算计数 +1
                    tool_started = time.monotonic()  # 记录起始单调时钟
                    try:
                        tool_result = await tool_executor(tool_call.name, tool_call.arguments)
                        result_text = json.dumps(tool_result, ensure_ascii=False, default=str)
                        tool_ok = (
                            bool(tool_result.get("ok", True))
                            if isinstance(tool_result, dict)
                            else True
                        )
                    except Exception as exc:  # noqa: BLE001 - 任何工具异常都转为观察结果喂回模型
                        result_text = json.dumps(
                            {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                            ensure_ascii=False,
                        )
                        tool_ok = False
                    tool_duration_ms = int((time.monotonic() - tool_started) * 1000)  # 毫秒耗时

                    # 缓存 KEYED 工具结果，供后续同参调用直接幂等复用
                    if spec.idempotency == IdempotencyKind.KEYED:
                        executed_keyed[_idempotency_key(tool_call.name, tool_call.arguments)] = (
                            result_text
                        )

                    # 发射工具审计事件（参数经 _redact 脱敏，防止密钥泄露到前端 SSE / 日志）
                    completed_payload = {
                        "tool_name": tool_call.name,
                        "risk": spec.risk.value,
                        "ok": tool_ok,
                        "duration_ms": tool_duration_ms,
                        "arguments": _redact(tool_call.arguments),
                        "result_preview": result_text[:500],
                    }
                    events.append({"event_type": "tool.completed", "payload": completed_payload})
                    await self._emit(emit_event, "tool.completed", completed_payload)

                    # 把截断后的工具结果追加为 role="tool" 消息（单条上限 8000 字符）
                    messages.append(
                        ModelMessage(
                            role="tool",
                            content=result_text[:8000],
                            name=tool_call.name,
                            tool_call_id=tool_call.id,
                        )
                    )

        else:
            # while 循环自然耗尽（未通过 break 退出）→ 说明达到最大迭代次数仍未收尾
            return AgentResult(
                success=False,
                output={"reason": "max_iterations_reached", "iterations": iteration},
                usage=budget.to_dict(),
                events=events,
            )

        # ── 4. 正常完成：封装最终输出与资源用量返回 ───────────────
        output = {
            "content": last_response.content if last_response else "",
            "usage": budget.to_dict(),
            "iterations": iteration,
            "strategy": strategy_name,
        }

        return AgentResult(
            success=True,
            output=output,
            usage=budget.to_dict(),
            events=events,
        )

    # ── 内部辅助方法 ────────────────────────────────────────────

    def _build_budget(self, request: AgentRequest, profile: AgentProfile) -> BudgetLedger:
        """按请求中的预算配置初始化 BudgetLedger 并记录起始时间。"""
        limits = BudgetLimits(
            max_model_tokens=request.budget.get("max_model_tokens"),
            max_tool_calls=request.budget.get("max_tool_calls"),
            max_wall_time_seconds=request.budget.get("max_wall_time_seconds"),
            max_cost_usd=request.budget.get("max_cost_usd"),
        )
        import time

        ledger = BudgetLedger(request.run_id, limits)  # 创建绑定到当前 Run 的预算账本
        ledger.started_at = time.monotonic()  # 启动墙钟计时
        return ledger

    def _build_initial_messages(
        self, request: AgentRequest, profile: AgentProfile
    ) -> list[ModelMessage]:
        """
        通过 `ContextEngine` 构造初始 `[system, user]` 对话消息列表（Prompt Cache 友好模式）：
        - 静态不变前缀（安全规则 + 角色说明 + L2 仓库硬规则 + 防注入声明）稳定留在 `system` 吃满 KV Cache；
        - 动态不可信数据（L4 长期记忆 + 检索代码片段）经 `<retrieved_context>` 防逃逸隔离包装与分层裁剪后放入 `user`。
        """
        from repoforge_core.contexts import ContextBudget, ContextEngine

        safety_rules = (
            "规则:\n"
            "- 每次只调用一个工具\n"
            f"- 最多 {profile.max_iterations} 次迭代\n"
            "- 只在有充分把握时才给出最终答案\n"
            "- 引用证据时标注来源"
        )
        agent_role = f"你是 {profile.key}，版本 {profile.version}。\n\n{profile.purpose}"
        context_limit = int(request.budget.get("max_context_tokens") or self.max_context_tokens)
        engine = ContextEngine(budget=ContextBudget(total_tokens=max(1024, context_limit)))
        return engine.build(
            safety_rules=safety_rules,
            agent_role=agent_role,
            user_project=request.rules_context,
            memory=list(request.memory_chunks) if request.memory_chunks else None,
            knowledge=list(request.knowledge_chunks) if request.knowledge_chunks else None,
            user_message=request.objective,
            cache_friendly=True,
        )

    def _build_tools_for_model(self, allowed_names: tuple[str, ...]) -> list[dict[str, Any]]:
        """只把白名单中已注册的工具转为 OpenAI Function Calling JSON Schema。"""
        tools: list[dict[str, Any]] = []
        for name in allowed_names:
            spec = self.tool_registry.get(name)  # 查询工具规格
            if spec:
                tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": spec.name,
                            "description": spec.description,
                            "parameters": spec.input_schema,
                        },
                    }
                )
        return tools

    @staticmethod
    async def _emit(emitter: EventEmitter | None, event_type: str, payload: dict[str, Any]) -> None:
        """安全发射事件（未注入 emitter 时空操作）。"""
        if emitter:
            await emitter(HarnessEvent(event_type=event_type, payload=payload))


def create_harness(
    model: ChatModel,
    tool_registry: ToolRegistry | None = None,
    policy_engine: PolicyEngine | None = None,
) -> AgentHarness:
    """创建 AgentHarness 实例的便捷工厂函数。"""
    return AgentHarness(
        model=model,
        tool_registry=tool_registry,
        policy_engine=policy_engine,
    )


# ═════════════════════════════════════════════════════════════════
# 辅助函数：死循环指纹、幂等键、参数脱敏、上下文窗口自动压缩
# ═════════════════════════════════════════════════════════════════


def _tool_calls_fingerprint(tool_calls: list[Any]) -> str:
    """计算本轮所有工具调用的稳定 SHA-1 指纹（sort_keys=True 消除参数键序干扰）。"""
    canonical_parts: list[str] = []
    for call in tool_calls:
        args = call.arguments if isinstance(call.arguments, dict) else {}
        args_canonical = json.dumps(args, sort_keys=True, default=str, ensure_ascii=False)
        canonical_parts.append(f"{call.name}|{args_canonical}")  # 拼接 工具名|规范化参数

    blob = "\n".join(canonical_parts)  # 合并本轮所有调用
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()  # 返回稳定指纹


def _idempotency_key(tool_name: str, arguments: dict[str, Any]) -> str:
    """计算单个 KEYED 工具的幂等键（同名同参 → 相同 SHA-1 键）。"""
    canonical = json.dumps(arguments, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha1(f"{tool_name}|{canonical}".encode()).hexdigest()


# 审计事件脱敏关键字清单（键名包含任一子串即替换为 "***"）
_SENSITIVE_KEYS = ("key", "token", "secret", "password", "authorization", "cookie")


def _redact(arguments: dict[str, Any]) -> dict[str, Any]:
    """对工具调用参数做敏感字段打码与超长文本截断，保护审计日志与 SSE 安全。"""
    redacted: dict[str, Any] = {}
    for key, value in arguments.items():
        if any(s in key.lower() for s in _SENSITIVE_KEYS):  # 命中敏感键名
            redacted[key] = "***"
        elif isinstance(value, str) and len(value) > 500:  # 超长代码内容截断
            redacted[key] = value[:500] + "...(截断)"
        else:
            redacted[key] = value  # 普通字段原样保留
    return redacted


def _estimate_message_tokens(msg: ModelMessage) -> int:
    """快速估算单条消息占用的 Token 数（中英代码混合按约 3 字符/Token 估算）。"""
    chars = len(msg.content or "")  # 统计正文字符数
    for tc in msg.tool_calls:  # 累加 tool_calls 名称与参数体积
        chars += len(tc.name) + len(tc.raw_arguments or json.dumps(tc.arguments, default=str))
    return max(4, chars // 3)  # 保底 4 Token


def _group_atomic_turns(middle: list[ModelMessage]) -> list[list[ModelMessage]]:
    """
    将中间历史消息切分为不可分割的原子交互轮次：
    每个 `assistant(tool_calls)` 与其紧随的全部 `role="tool"` 响应必须绑定在同一组，
    防止归档丢弃时拆散配对导致 OpenAI/DeepSeek API 报 HTTP 400。
    """
    groups: list[list[ModelMessage]] = []
    idx = 0
    while idx < len(middle):
        msg = middle[idx]
        if msg.role == "assistant" and msg.tool_calls:
            group = [msg]
            idx += 1
            while idx < len(middle) and middle[idx].role == "tool":
                group.append(middle[idx])
                idx += 1
            groups.append(group)
        else:
            groups.append([msg])
            idx += 1
    return groups


def _compact_messages_if_needed(
    messages: list[ModelMessage],
    *,
    max_context_tokens: int,
    recent_keep: int = 4,
    tool_preview_chars: int = 220,
) -> dict[str, int] | None:
    """
    两阶段上下文窗口自动压缩（原地修改 `messages`）：
    - **阶段 1（保结构压正文）**：仅压缩中间历史区 `[2, tail_start)` 中冗长的 `tool` / `assistant` 正文，
      保留全部 `tool_call_id` 配对链；
    - **阶段 2（超长会话整轮归档兜底）**：若阶段 1 压完仍超过 `max_context_tokens`（例如 15~20 轮超长迭代），
      按原子交互轮次（`assistant(tool_calls)` + 对应全部 `tool` 作为整体）从最老轮次起归档丢弃，
      并在索引 2 处插入一条紧凑摘要，既守住上下文硬上限，又 100% 保持 OpenAI 消息协议合法。

    关键不变式：
    1. 永远完整保留前 2 条（`system` 静态规则 + 初始 `user` 任务目标）；
    2. 永远完整保留尾部最近 `recent_keep` 条热点消息（且自动向左对齐包含配对的 `assistant(tool_calls)`）。
    """
    if max_context_tokens <= 0 or len(messages) <= 2 + recent_keep:  # 消息数还不多直接跳过
        return None

    tokens_before = sum(_estimate_message_tokens(m) for m in messages)  # 估算压缩前总 Token
    if tokens_before <= max_context_tokens:  # 未超阈值则零开销返回
        return None

    tail_start = max(2, len(messages) - recent_keep)  # 计算尾部热点区起始下标
    # 若热点区第一条恰好是 role="tool"，必须往前扩展直到包含配对的 assistant(tool_calls)
    while tail_start > 2 and messages[tail_start].role == "tool":
        tail_start -= 1

    # ── 阶段 1：压缩中间历史区冗长正文（不删消息，保持全部 tool_call_id 配对完整）──
    compacted_count = 0
    for idx in range(2, tail_start):
        msg = messages[idx]
        if msg.role == "tool" and len(msg.content) > tool_preview_chars + 100:
            orig_len = len(msg.content)
            preview = msg.content[:tool_preview_chars].replace("\n", " ")
            msg.content = (
                f"[compacted tool={msg.name or 'unknown'} orig_chars={orig_len}] "
                f"{preview} ...(历史观测已压缩，如需细节可重新调用工具)"
            )
            compacted_count += 1
        elif msg.role == "assistant" and not msg.tool_calls and len(msg.content) > 500:
            orig_len = len(msg.content)
            msg.content = f"{msg.content[:350]} ...[compacted assistant orig_chars={orig_len}]"
            compacted_count += 1

    # ── 阶段 2：若阶段 1 后仍超预算，按原子轮次归档最老的历史交互（绝不拆散 tool_calls/tool 配对）──
    tokens_mid = sum(_estimate_message_tokens(m) for m in messages)
    archived_turns = 0
    if tokens_mid > max_context_tokens and tail_start > 2:
        middle = messages[2:tail_start]
        groups = _group_atomic_turns(middle)
        # 若最前一条已是上一轮生成的归档摘要，先剥离累加其历史计数避免堆叠多条摘要
        prior_archived = 0
        if (
            groups
            and len(groups[0]) == 1
            and groups[0][0].role == "assistant"
            and groups[0][0].content.startswith("[archived_history:")
        ):
            import re

            m = re.search(r"omitted (\d+) earlier turns", groups[0][0].content)
            if m:
                prior_archived = int(m.group(1))
            groups.pop(0)

        kept_groups = list(groups)
        current_tokens = (
            sum(_estimate_message_tokens(m) for m in messages[:2])
            + sum(_estimate_message_tokens(m) for g in kept_groups for m in g)
            + sum(_estimate_message_tokens(m) for m in messages[tail_start:])
        )
        while current_tokens > max_context_tokens and kept_groups:
            dropped = kept_groups.pop(0)
            archived_turns += 1
            current_tokens -= sum(_estimate_message_tokens(m) for m in dropped)

        if archived_turns > 0:
            total_omitted = prior_archived + archived_turns
            summary_msg = ModelMessage(
                role="assistant",
                content=(
                    f"[archived_history: omitted {total_omitted} earlier turns "
                    "to stay within context window; rely on current objective and recent tool results]"
                ),
            )
            rebuilt_middle = [summary_msg] + [m for g in kept_groups for m in g]
            messages[2:tail_start] = rebuilt_middle

    if compacted_count == 0 and archived_turns == 0:
        return None

    tokens_after = sum(_estimate_message_tokens(m) for m in messages)
    return {
        "tokens_before": tokens_before,
        "tokens_after": tokens_after,
        "saved_tokens": max(0, tokens_before - tokens_after),
        "compacted_messages": compacted_count,
        "archived_turns": archived_turns,
    }
