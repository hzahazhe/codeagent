"""
任务复杂度路由器（Fast Path）与受控并行多智能体 DAG 端到端测试 ────────

覆盖生产演进的两大核心升级：
1. 零成本复杂度路由器（`classify_task_complexity` + `complexity_router` + `fast_plan`）：
   - 单文件明确改动自动分流 Fast Path，省去 `research_agent` + `plan_agent` 两轮 LLM 调用，
     同时完整保留 `plan_verifier` → `approval_gate` → `coding_agent` → `test_agent` → `review_agent` → `result_verifier` 安全闭环；
   - 重构/跨模块/多文件/敏感路径/未指明文件自动保守走完整 11 节点 Full Path。
2. 受控并行多智能体 DAG（`Coordinator` + `ParallelDAGExecutor` + `build_coding_decomposition`）：
   - 独立子任务真并发（受 `RoleSpec.max_concurrency` 信号量限流）；
   - 有依赖的波次严格按拓扑顺序等待，并将上游证据注入 `dependency_outputs`；
   - 上游失败自动级联阻塞下游（`TaskStatus.BLOCKED`），不浪费预算；
   - 权限单调衰减交集 + 层级 `BudgetReservation`（含 `synthesis_reserve` 保底）；
   - 端到端接入 LangGraph `coding_agent`：多文件已批准计划自动触发并行修改并通过真实 `pytest` 与审查验证。
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import MemorySaver
from repoforge_core.agents.harness import HarnessEvent
from repoforge_core.agents.model_provider import (
    FakeChatModel,
    ModelRequest,
    ModelResponse,
    ToolCall,
)
from repoforge_core.graphs.langgraph_impl import (
    GraphServices,
    classify_task_complexity,
    compile_software_change_graph,
)
from repoforge_core.multiagent import (
    Coordinator,
    ParallelDAGExecutor,
    PermissionScope,
    SubTaskExecutionContext,
    SubTaskSpec,
    TaskStatus,
    build_coding_decomposition,
    default_role_specs,
)
from repoforge_core.tools.builtin import create_executor


def _init_git_repo(repo: Path) -> None:
    """初始化干净的临时 Git 仓库基线，确保 git diff / status 准确工作。"""
    for cmd in (
        ["git", "init", "--quiet"],
        ["git", "add", "-A"],
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
    ):
        subprocess.run(cmd, cwd=repo, check=True, capture_output=True)


# ── 1. 复杂度路由器分类规则单元测试 ──────────────────────────────


def test_complexity_router_classifies_fast_vs_full(tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_text("def add(a, b): return a - b\n", encoding="utf-8")
    (tmp_path / "other.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")

    # 1) 明确指定单个存在文件 + 简洁改动 -> Fast Path
    path, _reason, targets = classify_task_complexity(
        "修改 calc.py 中的 add 函数，把减法改成加法", repo_root=tmp_path
    )
    assert path == "fast"
    assert targets == ["calc.py"]

    # 2) 未指定文件名 -> Full Path（需要 research_agent 先定位）
    path2, _, _ = classify_task_complexity("修复 add 函数的减法 bug", repo_root=tmp_path)
    assert path2 == "full"

    # 3) 指定多个文件 -> Full Path（后续可走多智能体并行修改）
    path3, _, _ = classify_task_complexity("同时修改 calc.py 和 other.py", repo_root=tmp_path)
    assert path3 == "full"

    # 4) 含“重构”等复杂关键词 -> 即使只提 1 个文件也强制 Full Path
    path4, _, _ = classify_task_complexity("重构 calc.py 的全部架构", repo_root=tmp_path)
    assert path4 == "full"

    # 5) 提及受保护路径 .env -> 强制 Full Path 接受完整校验
    path5, _, _ = classify_task_complexity("修改 .env 里的配置", repo_root=tmp_path)
    assert path5 == "full"

    # 6) 显式强制 full 覆盖 -> Full Path
    path6, _, _ = classify_task_complexity(
        "修改 calc.py 注释", repo_root=tmp_path, routing_mode="full"
    )
    assert path6 == "full"


# ── 2. Fast Path 端到端 LangGraph 测试（跳过 research + plan 两轮 LLM）──


async def test_fast_path_end_to_end_skips_research_and_plan_llm(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _init_git_repo(repo)

    # 仅准备 3 个模型响应（coding 调工具 -> coding 总结 -> review），
    # 没有任何 research_agent 或 plan_agent 的响应！如果没走 Fast Path，FakeChatModel 会立刻错位失败。
    model = FakeChatModel(
        responses=[
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="fast-edit-1",
                        name="workspace.edit_file",
                        arguments={
                            "path": "calc.py",
                            "old_text": "return a - b",
                            "new_text": "return a + b",
                        },
                    )
                ],
                finish_reason="tool_calls",
                usage={"total_tokens": 110},
            ),
            ModelResponse(content="已快速将 calc.py 的减法改为加法。", usage={"total_tokens": 40}),
            ModelResponse(
                content=json.dumps({"approved": True, "concerns": []}),
                usage={"total_tokens": 50},
            ),
        ]
    )

    events: list[HarnessEvent] = []

    async def emit(ev: HarnessEvent) -> None:
        events.append(ev)

    services = GraphServices(
        model=model,
        tool_executor=create_executor(repo, read_only=False),
        emit=emit,
        repo_root=str(repo),
        require_approval=False,
        enable_fast_path=True,
    )
    graph = compile_software_change_graph(services, checkpointer=MemorySaver())
    result = await graph.ainvoke(
        {
            "run_id": "11111111-1111-1111-1111-111111111111",
            "task_id": "22222222-2222-2222-2222-222222222222",
            "objective": "修改 calc.py 中的 add 函数，将 return a - b 改为 return a + b",
            "status": "running",
            "repair_count": 0,
            "plan_attempt": 0,
        },
        {"configurable": {"thread_id": "fast-path-e2e"}, "recursion_limit": 40},
    )

    assert result["status"] == "completed"
    assert result["execution_path"] == "fast"
    assert result["verification_passed"] is True
    assert "return a + b" in (repo / "calc.py").read_text(encoding="utf-8")

    # 确认发出了 workflow.routed(fast) 事件，且完全跳过了 research_agent 和 plan_agent
    routed = [e for e in events if e.event_type == "workflow.routed"]
    assert routed and routed[0].payload["execution_path"] == "fast"
    started_nodes = {e.payload.get("node") for e in events if e.event_type == "node.started"}
    assert "research_agent" not in started_nodes
    assert "plan_agent" not in started_nodes


# ── 3. ParallelDAGExecutor 并发波次 + 权限衰减 + 预算预留 + 失败级联 ──


async def test_parallel_dag_executor_concurrency_permissions_budget_and_blocking() -> None:
    coordinator = Coordinator(role_specs=default_role_specs())
    plan = coordinator.decompose(
        goal="并行修改两个模块并汇总测试",
        tasks=[
            SubTaskSpec("code-1", "coding", "改模块 A", output_schema="Report", token_budget=2000),
            SubTaskSpec("code-2", "coding", "改模块 B", output_schema="Report", token_budget=2000),
            SubTaskSpec(
                "test-all",
                "test",
                "运行集成测试",
                dependencies=("code-1", "code-2"),
                output_schema="TestReport",
                token_budget=1000,
            ),
        ],
    )
    # 父级故意只给部分工具（不含 workspace.write_file），验证子任务权限单调衰减交集
    parent_perms = PermissionScope(
        tools=frozenset({"repository.read_file", "workspace.edit_file", "workspace.run_tests"}),
        write_allowed=True,
    )
    fragment = coordinator.validate_and_compile(
        plan, root_budget=6000, parent_permissions=parent_perms, synthesis_reserve=500
    )

    in_flight = 0
    max_observed_concurrency = 0
    captured_contexts: dict[str, SubTaskExecutionContext] = {}

    async def runner(ctx: SubTaskExecutionContext) -> dict[str, Any]:
        nonlocal in_flight, max_observed_concurrency
        captured_contexts[ctx.task.client_id] = ctx
        in_flight += 1
        max_observed_concurrency = max(max_observed_concurrency, in_flight)
        try:
            await asyncio.sleep(0.02)  # 制造并发重叠窗口，验证 Wave-1 两个子任务确实并发运行
            return {"ok": True, "tokens_used": 300, "file": ctx.task.client_id}
        finally:
            in_flight -= 1

    executor = ParallelDAGExecutor(coordinator=coordinator, parent_permissions=parent_perms)
    summary = await executor.execute(fragment, runner)

    assert max_observed_concurrency == 2  # Wave-1 两个独立 coding 任务真并发（受 max_concurrency=2 约束）
    assert summary.completed == ["code-1", "code-2", "test-all"]
    assert summary.uncompleted == []
    assert summary.budget_summary["waves"] == 2  # Wave-1: code-1 & code-2; Wave-2: test-all
    assert summary.budget_summary["actual_tokens_used"] == 900
    assert summary.budget_summary["synthesis_reserve"] == 500

    # 验证权限单调衰减：coding 角色虽声明了 workspace.write_file，但父级未授予 -> 交集中绝不包含
    code1_tools = captured_contexts["code-1"].effective_permissions.result.tools
    assert "workspace.edit_file" in code1_tools
    assert "workspace.write_file" not in code1_tools
    # 验证 Wave-2 收到了 Wave-1 两个前置依赖的输出证据
    assert set(captured_contexts["test-all"].dependency_outputs.keys()) == {"code-1", "code-2"}

    # 验证上游失败级联阻塞下游（下游置为 BLOCKED 且不浪费调用）
    frag2 = coordinator.validate_and_compile(
        plan, root_budget=6000, parent_permissions=parent_perms, synthesis_reserve=500
    )
    executed_ids: list[str] = []

    async def failing_runner(ctx: SubTaskExecutionContext) -> dict[str, Any]:
        executed_ids.append(ctx.task.client_id)
        if ctx.task.client_id == "code-1":
            return {"ok": False, "error": "boom", "tokens_used": 50}
        return {"ok": True, "tokens_used": 50}

    summary2 = await executor.execute(frag2, failing_runner)
    assert "test-all" not in executed_ids  # 下游被级联剪枝，根本未启动
    test_task = next(t for t in frag2.tasks if t.client_id == "test-all")
    assert test_task.status is TaskStatus.BLOCKED
    assert "test-all" in summary2.uncompleted


# ── 4. LangGraph 多文件已批准计划自动触发 Multi-Agent 并行修改端到端 ──


class _ParallelCodingDispatcherModel:
    """并发安全的脚本化模型：按消息内容决定响应，不受多任务并行调度顺序影响。"""

    name = "parallel-scripted-v1"

    async def complete(self, request: ModelRequest) -> ModelResponse:
        messages = request.messages
        full_text = "\n".join(m.content for m in messages)
        has_tool_result = any(m.role == "tool" for m in messages)

        # 1) plan_agent（需放在 research_agent 之前，因为 plan_agent 提示词中会包含上一阶段产出的 root_cause JSON）
        if '"test_commands"' in full_text:
            return ModelResponse(
                content=json.dumps(
                    {
                        "summary": "并行修复 mod_a.py 与 mod_b.py",
                        "changes": [
                            {"path": "mod_a.py", "action": "modify", "description": "return x + 1"},
                            {"path": "mod_b.py", "action": "modify", "description": "return x * 2"},
                        ],
                        "test_commands": ["pytest -q"],
                        "rollback": "git checkout -- .",
                    },
                    ensure_ascii=False,
                ),
                usage={"total_tokens": 120},
            )
        # 2) research_agent
        if '"root_cause"' in full_text:
            return ModelResponse(
                content=json.dumps(
                    {
                        "relevant_files": ["mod_a.py", "mod_b.py"],
                        "key_symbols": ["fn_a", "fn_b"],
                        "current_behavior": "两个模块各有一个返回值 bug",
                        "root_cause": "mod_a 少加 1，mod_b 少乘 2",
                        "confidence": 0.95,
                    },
                    ensure_ascii=False,
                ),
                usage={"total_tokens": 100},
            )
        # 3) review_agent
        if "请审查以下代码变更" in full_text:
            return ModelResponse(
                content=json.dumps({"approved": True, "concerns": []}),
                usage={"total_tokens": 80},
            )
        # 4) 并行编码子任务：按目标文件名精准分发编辑工具调用
        if has_tool_result:
            return ModelResponse(content="子任务已完成目标文件修复。", usage={"total_tokens": 50})
        if "只修改目标文件 `mod_a.py`" in full_text:
            return ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="edit-a",
                        name="workspace.edit_file",
                        arguments={
                            "path": "mod_a.py",
                            "old_text": "return x",
                            "new_text": "return x + 1",
                        },
                    )
                ],
                finish_reason="tool_calls",
                usage={"total_tokens": 150},
            )
        if "只修改目标文件 `mod_b.py`" in full_text:
            return ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="edit-b",
                        name="workspace.edit_file",
                        arguments={
                            "path": "mod_b.py",
                            "old_text": "return x",
                            "new_text": "return x * 2",
                        },
                    )
                ],
                finish_reason="tool_calls",
                usage={"total_tokens": 150},
            )
        return ModelResponse(content="done", usage={"total_tokens": 10})


async def test_langgraph_multi_file_plan_executes_parallel_multiagent_dag(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod_a.py").write_text("def fn_a(x):\n    return x\n", encoding="utf-8")
    (repo / "mod_b.py").write_text("def fn_b(x):\n    return x\n", encoding="utf-8")
    (repo / "test_mods.py").write_text(
        "from mod_a import fn_a\nfrom mod_b import fn_b\n\n"
        "def test_both():\n    assert fn_a(2) == 3\n    assert fn_b(3) == 6\n",
        encoding="utf-8",
    )
    _init_git_repo(repo)

    events: list[HarnessEvent] = []

    async def emit(ev: HarnessEvent) -> None:
        events.append(ev)

    services = GraphServices(
        model=_ParallelCodingDispatcherModel(),  # type: ignore[arg-type]
        tool_executor=create_executor(repo, read_only=False),
        emit=emit,
        repo_root=str(repo),
        require_approval=False,
        enable_fast_path=True,
        enable_parallel_multiagent=True,
    )
    graph = compile_software_change_graph(services, checkpointer=MemorySaver())
    result = await graph.ainvoke(
        {
            "run_id": "33333333-3333-3333-3333-333333333333",
            "task_id": "44444444-4444-4444-4444-444444444444",
            "objective": "同时修复 mod_a.py 和 mod_b.py 的返回值计算错误",
            "status": "running",
            "repair_count": 0,
            "plan_attempt": 0,
        },
        {"configurable": {"thread_id": "parallel-multiagent-e2e"}, "recursion_limit": 50},
    )

    assert result["status"] == "completed"
    assert result["execution_path"] == "full"  # 多文件自动走 Full Path
    assert result["verification_passed"] is True
    assert "return x + 1" in (repo / "mod_a.py").read_text(encoding="utf-8")
    assert "return x * 2" in (repo / "mod_b.py").read_text(encoding="utf-8")

    # 确认真正走了 Coordinator + ParallelDAGExecutor 并记录完整预算与波次汇总
    ma = result["multiagent_summary"]
    assert ma["enabled"] is True
    assert set(ma["completed"]) == {"code-1", "code-2"}
    assert ma["uncompleted"] == []
    assert ma["budget_summary"]["waves"] == 1  # 两个独立文件在 1 个波次内并行完成！
    assert any(e.event_type == "multiagent.dag_compiled" for e in events)
    assert any(e.event_type == "multiagent.dag_completed" for e in events)


def test_build_coding_decomposition_supports_file_dependencies() -> None:
    """验证 build_coding_decomposition 能解析文件间 depends_on 并编译出合法无环 DAG。"""
    decomp = build_coding_decomposition(
        goal="新增功能并补单测",
        changes=[
            {"path": "app/service.py", "action": "modify", "description": "加核心逻辑"},
            {
                "path": "tests/test_service.py",
                "action": "modify",
                "description": "补单测",
                "depends_on": ["app/service.py"],
            },
        ],
        root_budget=10_000,
        synthesis_reserve=2_000,
    )
    coordinator = Coordinator(role_specs=default_role_specs())
    frag = coordinator.validate_and_compile(
        decomp,
        root_budget=10_000,
        parent_permissions=PermissionScope(write_allowed=True),
        synthesis_reserve=2_000,
    )
    assert frag.edges["code-1"] == ()
    assert frag.edges["code-2"] == ("code-1",)
    assert frag.budget_ledger is not None
    assert frag.budget_ledger.total_reserved() <= 8_000
