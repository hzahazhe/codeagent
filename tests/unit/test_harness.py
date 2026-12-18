"""
Agent Harness 的治理能力测试 ─────────────────────────────────

这里只测 Harness 本身的核心机制，不测 Graph 编排：

1. 循环检测：模型连续多轮发出完全相同的工具调用 → 提前终止（loop_detected）
2. 幂等键：KEYED 工具（如 write_file）相同参数只执行一次，重复调用复用结果
3. 预算耗尽 / 最大迭代次数耗尽时优雅退出

这些都是"治理层"的可靠性保证，是 RepoForge 区别于
"裸调模型"的关键。
"""

from __future__ import annotations

from uuid import uuid4

from repoforge_core.agents.harness import AgentHarness, AgentRequest
from repoforge_core.agents.model_provider import FakeChatModel, ModelResponse, ToolCall
from repoforge_core.agents.profiles import AgentProfile
from repoforge_core.tools.policy import sandboxed_after_approval


def _profile(max_iterations: int = 8) -> AgentProfile:
    return AgentProfile(
        key="test_agent",
        purpose="测试用 Agent",
        allowed_tools=("workspace.write_file",),
        max_iterations=max_iterations,
    )


def _request() -> AgentRequest:
    return AgentRequest(
        run_id=uuid4(),
        node_execution_id=uuid4(),
        objective="测试",
        allowed_tools=("workspace.write_file",),
    )


def _tool_call(name: str, arguments: dict) -> ToolCall:
    return ToolCall(id="call-1", name=name, arguments=arguments)


def _harness(model: FakeChatModel) -> AgentHarness:
    # 用"审批后沙箱"策略：允许在隔离工作区内读/写/执行，
    # 这样 write_file 不会被默认只读策略拦下，能真正走到执行与幂等键逻辑。
    return AgentHarness(model, policy_engine=sandboxed_after_approval())


async def test_loop_detection_stops_run():
    """模型连续 3 轮发出完全相同的工具调用 → 判定死循环并终止。"""
    # 模型永远回复"调用 write_file 写同一个文件"
    looping = ModelResponse(
        tool_calls=[_tool_call("workspace.write_file", {"path": "a.py", "content": "x=1"})],
        finish_reason="function_call",
    )
    model = FakeChatModel(responses=[looping] * 10)

    harness = _harness(model)
    calls: list[tuple[str, dict]] = []

    async def executor(name: str, args: dict) -> dict:
        calls.append((name, args))
        return {"ok": True}

    result = await harness.execute(_request(), _profile(max_iterations=10), executor)

    assert result.success is False
    assert result.output["reason"] == "loop_detected"
    # 循环检测应在 3 轮重复后立刻终止，而不是跑满 10 次迭代
    # 第 1 轮建立指纹，第 2/3/4 轮重复计数递增，第 4 轮达到阈值终止
    assert result.output["iterations"] == 4
    assert len(calls) < 10


async def test_keyed_tool_executes_once():
    """KEYED 工具相同参数只执行一次，重复调用复用结果不重复执行。"""
    # 第一轮调用 write_file，第二轮还是调用 write_file（相同参数）
    first = ModelResponse(
        tool_calls=[_tool_call("workspace.write_file", {"path": "a.py", "content": "x=1"})],
        finish_reason="function_call",
    )
    second = ModelResponse(
        tool_calls=[_tool_call("workspace.write_file", {"path": "a.py", "content": "x=1"})],
        finish_reason="function_call",
    )
    done = ModelResponse(content="完成", finish_reason="stop")
    model = FakeChatModel(responses=[first, second, done])

    harness = _harness(model)
    calls: list[tuple[str, dict]] = []

    async def executor(name: str, args: dict) -> dict:
        calls.append((name, args))
        return {"ok": True}

    result = await harness.execute(_request(), _profile(), executor)

    assert result.success is True
    # write_file 是 KEYED 工具：两次相同调用只真正执行一次
    assert len(calls) == 1


async def test_keyed_tool_different_args_executes_both():
    """KEYED 工具参数不同 → 各自执行（幂等键不同）。"""
    first = ModelResponse(
        tool_calls=[_tool_call("workspace.write_file", {"path": "a.py", "content": "x=1"})],
        finish_reason="function_call",
    )
    second = ModelResponse(
        tool_calls=[_tool_call("workspace.write_file", {"path": "b.py", "content": "y=2"})],
        finish_reason="function_call",
    )
    done = ModelResponse(content="完成", finish_reason="stop")
    model = FakeChatModel(responses=[first, second, done])

    harness = _harness(model)
    calls: list[tuple[str, dict]] = []

    async def executor(name: str, args: dict) -> dict:
        calls.append((name, args))
        return {"ok": True}

    await harness.execute(_request(), _profile(), executor)
    assert len(calls) == 2


async def test_max_iterations_reached():
    """模型一直要求调用工具、永远不结束 → 达到上限后优雅退出。"""
    # 每次都调用「不同」参数的 write_file，避免触发循环检测，
    # 这样能单独验证 max_iterations 耗尽路径。
    responses = [
        ModelResponse(
            tool_calls=[_tool_call("workspace.write_file", {"path": f"f{i}.py", "content": "x=1"})],
            finish_reason="function_call",
        )
        for i in range(5)
    ]
    model = FakeChatModel(responses=responses)

    harness = _harness(model)

    async def executor(name: str, args: dict) -> dict:
        return {"ok": True}

    result = await harness.execute(_request(), _profile(max_iterations=3), executor)
    assert result.success is False
    assert result.output["reason"] == "max_iterations_reached"


async def test_harness_appends_assistant_tool_calls_and_tool_call_id():
    """多轮工具调用必须先追加 assistant(tool_calls)，再追加带 tool_call_id 的 tool 消息。"""
    step1 = ModelResponse(
        tool_calls=[
            ToolCall(
                id="call_xyz_1",
                name="workspace.write_file",
                arguments={"path": "a.py", "content": "x=1"},
            )
        ],
        finish_reason="tool_calls",
    )
    step2 = ModelResponse(content="已完成修改", finish_reason="stop")
    model = FakeChatModel(responses=[step1, step2])

    harness = _harness(model)

    async def executor(name: str, args: dict) -> dict:
        return {"ok": True}

    result = await harness.execute(_request(), _profile(), executor)
    assert result.success is True
    assert len(result.events) >= 2
    assert len(model.recorded_requests) == 2

    second_req_messages = model.recorded_requests[1].messages
    assert second_req_messages[-2].role == "assistant"
    assert second_req_messages[-2].tool_calls[0].id == "call_xyz_1"
    assert second_req_messages[-1].role == "tool"
    assert second_req_messages[-1].tool_call_id == "call_xyz_1"


async def test_harness_feeds_parse_error_back_to_model():
    """工具参数 JSON 畸形时，Harness 应将错误作为 tool 观察消息回传，允许模型自纠。"""
    bad = ModelResponse(
        tool_calls=[
            ToolCall(
                id="call_bad_json",
                name="workspace.write_file",
                arguments={},
                raw_arguments="{broken",
                parse_error="Invalid JSON arguments",
            )
        ],
        finish_reason="tool_calls",
    )
    fixed = ModelResponse(content="修正完毕", finish_reason="stop")
    model = FakeChatModel(responses=[bad, fixed])
    called = []

    async def executor(name: str, args: dict) -> dict:
        called.append(name)
        return {"ok": True}

    result = await _harness(model).execute(_request(), _profile(), executor)
    assert result.success is True
    assert called == []  # 畸形调用不应被执行
    tool_msg = model.recorded_requests[1].messages[-1]
    assert tool_msg.role == "tool"
    assert tool_msg.tool_call_id == "call_bad_json"
    assert "Invalid arguments" in tool_msg.content
