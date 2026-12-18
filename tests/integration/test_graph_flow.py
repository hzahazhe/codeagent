"""
端到端流程测试（不依赖数据库）────────────────────────────────

这个测试回答一个很实际的问题：
**"把各个零件拼起来之后，Agent 真的能从头跑到尾吗？"**

它不需要 Postgres / Redis / Celery，因为它用：
- MemorySaver 代替 PostgresSaver（checkpoint 存在内存里）
- FakeChatModel 代替真实大模型（返回预设的、确定性的响应）
- 临时目录里的真实 Git 仓库 + 真实 pytest

覆盖的关键行为：
1. 计划产出后确实会**停在审批门**（interrupt）；
2. 批准后从 checkpoint 恢复，**不会重头再跑研究/计划**；
3. 编码 Agent 通过工具真的改了文件；
4. 测试节点真的执行了 pytest 并读到退出码；
5. 审查 + 验证通过后状态变成 completed；
6. 整个过程中事件被发出来了（前端能看到）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from repoforge_core.agents.harness import HarnessEvent
from repoforge_core.agents.model_provider import FakeChatModel, ModelResponse, ToolCall
from repoforge_core.graphs.langgraph_impl import GraphServices, compile_software_change_graph
from repoforge_core.tools.builtin import create_executor


def _make_repo(tmp_path: Path) -> Path:
    """造一个带"错误实现"的迷你仓库，让 Agent 有活可干。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )

    # 建一个真实 git 仓库，这样 workspace.list_changes / get_diff 才有意义
    for cmd in (
        ["git", "init", "--quiet"],
        ["git", "add", "-A"],
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
    ):
        subprocess.run(cmd, cwd=repo, check=True, capture_output=True)

    return repo


def _scripted_model() -> FakeChatModel:
    """
    按节点顺序准备模型响应。

    顺序必须和真实执行顺序一致：
    研究 → 计划 → 编码(调工具) → 编码(总结) → 审查
    注意测试节点只在失败时才叫模型，这个用例里测试会通过，所以不占一格。
    """
    return FakeChatModel(
        responses=[
            # 1. research_agent
            ModelResponse(
                content=json.dumps(
                    {
                        "relevant_files": ["calc.py"],
                        "key_symbols": ["add"],
                        "current_behavior": "add 做的是减法",
                        "root_cause": "实现写成了 a - b",
                        "confidence": 0.9,
                    },
                    ensure_ascii=False,
                ),
                usage={"total_tokens": 120},
            ),
            # 2. planning_agent
            ModelResponse(
                content=json.dumps(
                    {
                        "summary": "把 add 的减法改成加法",
                        "changes": [
                            {
                                "path": "calc.py",
                                "action": "modify",
                                "description": "return a + b",
                                "risk": "low",
                            }
                        ],
                        "test_commands": ["pytest -q"],
                        "rollback": "git checkout calc.py",
                    },
                    ensure_ascii=False,
                ),
                usage={"total_tokens": 150},
            ),
            # 3. coding_agent：先调工具改文件
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="workspace.write_file",
                        arguments={
                            "path": "calc.py",
                            "content": "def add(a, b):\n    return a + b\n",
                        },
                    )
                ],
                finish_reason="tool_calls",
                usage={"total_tokens": 200},
            ),
            # 4. coding_agent：工具返回后再总结一句
            ModelResponse(content="已把 add 的实现改为加法。", usage={"total_tokens": 90}),
            # 5. review_agent
            ModelResponse(
                content=json.dumps({"approved": True, "concerns": []}, ensure_ascii=False),
                usage={"total_tokens": 80},
            ),
        ]
    )


@pytest.mark.asyncio
async def test_software_change_flow_with_approval(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    events: list[HarnessEvent] = []

    async def emit(event: HarnessEvent) -> None:
        events.append(event)

    services = GraphServices(
        model=_scripted_model(),
        tool_executor=create_executor(repo, read_only=False),
        emit=emit,
        retrieval=None,  # 没有数据库：跳过向量/全文检索
        repository_id="00000000-0000-0000-0000-000000000000",
        require_approval=True,
    )

    graph = compile_software_change_graph(services, checkpointer=MemorySaver())
    config = {"configurable": {"thread_id": "test-run"}, "recursion_limit": 40}
    initial = {
        "run_id": "11111111-1111-1111-1111-111111111111",
        "task_id": "22222222-2222-2222-2222-222222222222",
        "objective": "修复 add 函数：它做成了减法，应该是加法",
        "status": "running",
        "repair_count": 0,
        "plan_attempt": 0,
    }

    # ── 第一次执行：应该在审批门停下 ──────────────────
    await graph.ainvoke(initial, config)
    snapshot = await graph.aget_state(config)

    assert snapshot.next, "图应该在审批门暂停，而不是直接跑完"
    assert "approval_gate" in snapshot.next
    assert any(e.event_type == "approval.requested" for e in events)
    assert not any(e.event_type == "tool.completed" for e in events), "审批之前不应该发生任何写操作"

    # ── 批准后恢复执行 ────────────────────────────────
    await graph.ainvoke(Command(resume={"approved": True, "reason": "计划没问题"}), config)
    final = await graph.aget_state(config)

    assert final.values.get("status") == "completed", (
        f"最终状态应为 completed，实际 {final.values.get('status')}；"
        f"错误信息：{final.values.get('error_message')}"
    )
    assert "a + b" in (repo / "calc.py").read_text(encoding="utf-8")

    # 审批后确实发生了工具调用与测试执行
    event_types = [e.event_type for e in events]
    assert "tool.completed" in event_types
    assert event_types.count("node.started") >= 3

    verification = final.values.get("verification_report") or {}
    assert verification.get("verdict") == "pass"


@pytest.mark.asyncio
async def test_rejecting_plan_stops_before_writing(tmp_path: Path) -> None:
    """拒绝计划时：不应该有任何写操作，Run 直接判失败。"""
    repo = _make_repo(tmp_path)
    events: list[HarnessEvent] = []

    async def emit(event: HarnessEvent) -> None:
        events.append(event)

    services = GraphServices(
        model=_scripted_model(),
        tool_executor=create_executor(repo, read_only=False),
        emit=emit,
        require_approval=True,
    )
    graph = compile_software_change_graph(services, checkpointer=MemorySaver())
    config = {"configurable": {"thread_id": "test-reject"}, "recursion_limit": 40}

    await graph.ainvoke({"objective": "修复 add", "status": "running"}, config)
    await graph.ainvoke(Command(resume={"approved": False, "reason": "不允许改"}), config)
    final = await graph.aget_state(config)

    assert final.values.get("status") == "failed"
    assert "未获批准" in (final.values.get("error_message") or "")
    # 原始代码不能被改动
    assert "a - b" in (repo / "calc.py").read_text(encoding="utf-8")
    assert not any(e.event_type == "tool.completed" for e in events)


@pytest.mark.asyncio
async def test_empty_objective_fails_fast(tmp_path: Path) -> None:
    """空目标应该立刻失败，不浪费任何模型调用。"""
    repo = _make_repo(tmp_path)
    model = _scripted_model()

    services = GraphServices(
        model=model,
        tool_executor=create_executor(repo, read_only=False),
        emit=_noop_emit,
        require_approval=False,
    )
    graph = compile_software_change_graph(services, checkpointer=MemorySaver())
    await graph.ainvoke(
        {"objective": "   ", "status": "running"},
        {"configurable": {"thread_id": "t"}},
    )
    final = await graph.aget_state({"configurable": {"thread_id": "t"}})

    assert final.values.get("status") == "failed"
    assert model.call_count == 0, "目标为空时不应该调用模型"


async def _noop_emit(_event: HarnessEvent) -> None:
    """什么都不做的发射器（测试里不关心事件时用）。"""
    return None


if __name__ == "__main__":  # 便于单独调试
    sys.exit(pytest.main([__file__, "-v", "-s"]))
