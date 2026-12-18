"""
核心工程升级专项测试 ──────────────────────────────────────────

覆盖 5 项生产级增强能力：
1. workspace.edit_file 精准局部替换（唯一匹配 / 多匹配行号提示 / 安全拦截）
2. Repair Loop 闭环反馈注入（测试失败日志 + 根因分析 + 审查意见 + Diff）
3. AgentHarness 上下文窗口自动压缩（保护 system/user 与 assistant/tool 配对）
4. CodeAwareReranker & HttpReranker 两阶段重排与优雅降级
5. Run Trace 事件溯源聚合（节点 Spans / 工具耗时 / 治理统计）
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from repoforge_api.routes.runs import build_run_trace
from repoforge_core.agents.harness import (
    AgentHarness,
    AgentRequest,
    _compact_messages_if_needed,
)
from repoforge_core.agents.model_provider import (
    FakeChatModel,
    ModelMessage,
    ModelResponse,
    ToolCall,
)
from repoforge_core.agents.profiles import CODING_AGENT, AgentProfile
from repoforge_core.graphs.langgraph_impl import (
    _plan_retry_feedback_block,
    _repair_feedback_block,
)
from repoforge_core.retrieval.engine import RecallSource, RetrievalHit
from repoforge_core.retrieval.reranker import CodeAwareReranker, HttpReranker
from repoforge_core.tools.builtin import create_executor
from repoforge_core.tools.policy import readonly_policy, sandboxed_after_approval

# ── 1. workspace.edit_file 精准局部编辑 ──────────────────────────


async def test_edit_file_unique_replace_and_ambiguous_error(tmp_path: Path) -> None:
    target = tmp_path / "calc.py"
    target.write_text(
        "def add(a, b):\n    return a - b\n\ndef sub(a, b):\n    return a - b\n",
        encoding="utf-8",
    )
    executor = create_executor(tmp_path, read_only=False)

    # 命中多处且未设 replace_all → 报错并给出精确行号提示
    ambiguous = await executor(
        "workspace.edit_file",
        {"path": "calc.py", "old_text": "return a - b", "new_text": "return a + b"},
    )
    assert ambiguous["ok"] is False
    assert "[2, 5]" in ambiguous["error"]

    # 补充上下文确保唯一匹配 → 精准替换第 1 个函数而不影响第 2 个
    ok = await executor(
        "workspace.edit_file",
        {
            "path": "calc.py",
            "old_text": "def add(a, b):\n    return a - b",
            "new_text": "def add(a, b):\n    return a + b",
        },
    )
    assert ok["ok"] is True
    assert ok["data"]["replacements"] == 1
    assert ok["data"]["start_line"] == 1
    content = target.read_text(encoding="utf-8")
    assert "def add(a, b):\n    return a + b" in content
    assert "def sub(a, b):\n    return a - b" in content


async def test_edit_file_respects_readonly_and_protected_files(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("SECRET=123\n", encoding="utf-8")

    rw_exec = create_executor(tmp_path, read_only=False)
    blocked = await rw_exec(
        "workspace.edit_file",
        {"path": ".env", "old_text": "SECRET=123", "new_text": "SECRET=hacked"},
    )
    assert blocked["ok"] is False

    ro_exec = create_executor(tmp_path, read_only=True)
    ro_res = await ro_exec(
        "workspace.edit_file",
        {"path": ".env", "old_text": "SECRET=123", "new_text": "SECRET=hacked"},
    )
    assert ro_res["ok"] is False
    assert "只读" in ro_res["error"]

    # readonly_policy 也明确拒绝 workspace.edit_file
    assert "workspace.edit_file" in CODING_AGENT.allowed_tools
    assert "workspace.write_file" in CODING_AGENT.allowed_tools
    from repoforge_core.tools.policy import RiskLevel

    assert (
        readonly_policy().evaluate("workspace.edit_file", RiskLevel.WRITE, {"path": "a.py"}).denied
    )


# ── 2. Repair Loop & Plan Retry 反馈注入 ─────────────────────────


def test_repair_feedback_block_injects_test_and_review_failures() -> None:
    # 初次编码（repair_count=0）不注入反馈
    assert _repair_feedback_block({"repair_count": 0}) == ""

    feedback = _repair_feedback_block(
        {
            "repair_count": 1,
            "test_result": {
                "passed": False,
                "exit_code": 1,
                "stdout_tail": "AssertionError: assert None is not None",
                "analysis": {"suggested_fix": "返回 error 字段"},
            },
            "review_result": {
                "approved": False,
                "concerns": ["缺少边界条件处理"],
            },
            "code_changes": {"diff": "- return a\n+ return b\n"},
        }
    )
    assert "自动修复第 2 轮" in feedback
    assert "AssertionError" in feedback
    assert "返回 error 字段" in feedback
    assert "缺少边界条件处理" in feedback
    assert "+ return b" in feedback


def test_plan_retry_feedback_block_triggers_on_invalid_plan() -> None:
    assert _plan_retry_feedback_block({"plan_attempt": 0, "plan_valid": False}) == ""
    msg = _plan_retry_feedback_block(
        {"plan_attempt": 1, "plan_valid": False, "implementation_plan": {"changes": []}}
    )
    assert "未通过校验" in msg
    assert "changes" in msg


# ── 3. Harness 上下文窗口自动压缩 ────────────────────────────────


async def test_harness_compacts_old_tool_outputs_preserving_pairs() -> None:
    huge_payload = "x" * 3000
    messages = [
        ModelMessage(role="system", content="sys"),
        ModelMessage(role="user", content="fix bug"),
        ModelMessage(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="c1", name="repository.read_file", arguments={"path": "a.py"})],
        ),
        ModelMessage(
            role="tool",
            content=huge_payload,
            name="repository.read_file",
            tool_call_id="c1",
        ),
        ModelMessage(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="c2", name="repository.read_file", arguments={"path": "b.py"})],
        ),
        ModelMessage(
            role="tool",
            content="recent_output_must_stay_intact",
            name="repository.read_file",
            tool_call_id="c2",
        ),
    ]

    # recent_keep=2 保留最后两条（c2 的 assistant + tool），压缩早期 c1 的冗长 tool 输出
    info = _compact_messages_if_needed(messages, max_context_tokens=500, recent_keep=2)
    assert info is not None
    assert info["compacted_messages"] == 1
    assert info["saved_tokens"] > 500
    assert "[compacted tool=repository.read_file" in messages[3].content
    assert messages[3].tool_call_id == "c1"  # 配对 ID 必须保持完整
    assert messages[5].content == "recent_output_must_stay_intact"


async def test_harness_emits_context_compacted_event_during_loop() -> None:
    responses = [
        ModelResponse(
            tool_calls=[
                ToolCall(
                    id=f"call_{i}", name="repository.read_file", arguments={"path": f"f{i}.py"}
                )
            ],
            finish_reason="tool_calls",
        )
        for i in range(3)
    ] + [ModelResponse(content="done", finish_reason="stop")]
    model = FakeChatModel(responses=responses)
    harness = AgentHarness(
        model,
        policy_engine=sandboxed_after_approval(),
        max_context_tokens=400,
        recent_keep_messages=2,
    )
    profile = AgentProfile(
        key="reader",
        purpose="读文件",
        allowed_tools=("repository.read_file",),
        max_iterations=6,
    )
    req = AgentRequest(
        run_id=uuid4(),
        node_execution_id=uuid4(),
        objective="读取多个大文件",
        allowed_tools=("repository.read_file",),
    )

    async def big_reader(name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "content": "line = 1\n" * 400}

    result = await harness.execute(req, profile, big_reader)
    assert result.success is True
    compacted_events = [e for e in result.events if e["event_type"] == "agent.context_compacted"]
    assert len(compacted_events) >= 1
    assert compacted_events[0]["payload"]["saved_tokens"] > 0


# ── 4. CodeAwareReranker & HttpReranker ──────────────────────────


async def test_code_aware_reranker_promotes_stemmed_symbol_match() -> None:
    reranker = CodeAwareReranker()
    hits = [
        RetrievalHit(
            text="def helper(): return 1",
            file_path="app/utils.py",
            symbol_name="helper",
            source=RecallSource.LEXICAL,
            score=0.05,
        ),
        RetrievalHit(
            text="def authenticate(token: str) -> bool:\n    return bool(token)",
            file_path="app/auth.py",
            symbol_name="authenticate",
            source=RecallSource.SYMBOL,
            score=0.04,
        ),
    ]
    out = await reranker.rerank("How are users authenticated?", hits, top_k=2)
    assert out[0].file_path == "app/auth.py"


async def test_http_reranker_reorders_and_falls_back_on_error() -> None:
    def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 1, "relevance_score": 0.95},
                    {"index": 0, "relevance_score": 0.20},
                ]
            },
        )

    hits = [
        RetrievalHit(text="a", file_path="a.py", score=0.5),
        RetrievalHit(text="b", file_path="b.py", score=0.4),
    ]
    reranker = HttpReranker(
        endpoint="https://api.example.com/v1/rerank",
        model_name="bge-reranker-v2-m3",
        api_key="sk-test",
        transport=httpx.MockTransport(ok_handler),
    )
    out = await reranker.rerank("query", hits, top_k=2)
    assert [h.file_path for h in out] == ["b.py", "a.py"]

    # 外部接口 503 时优雅降级保持原顺序，不抛异常
    failing = HttpReranker(
        endpoint="https://api.example.com/v1/rerank",
        model_name="bge-reranker-v2-m3",
        transport=httpx.MockTransport(lambda req: httpx.Response(503, text="down")),
    )
    fallback_hits = [
        RetrievalHit(text="a", file_path="a.py", score=0.5),
        RetrievalHit(text="b", file_path="b.py", score=0.4),
    ]
    fb = await failing.rerank("query", fallback_hits, top_k=2)
    assert [h.file_path for h in fb] == ["a.py", "b.py"]


# ── 5. Run Trace 事件溯源聚合 ────────────────────────────────────


@dataclass
class _FakeEvent:
    seq: int
    event_type: str
    payload: dict[str, Any]
    created_at: datetime


def test_build_run_trace_aggregates_spans_tools_and_governance() -> None:
    t0 = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
    events = [
        _FakeEvent(1, "node.started", {"node": "coding_agent", "agent": "coding_agent"}, t0),
        _FakeEvent(
            2,
            "agent.context_compacted",
            {"saved_tokens": 1200, "compacted_messages": 2},
            t0 + timedelta(seconds=1),
        ),
        _FakeEvent(
            3,
            "tool.completed",
            {"tool_name": "workspace.edit_file", "ok": True, "duration_ms": 35},
            t0 + timedelta(seconds=2),
        ),
        _FakeEvent(
            4,
            "tool.idempotent_skip",
            {"tool_name": "workspace.edit_file"},
            t0 + timedelta(seconds=2),
        ),
        _FakeEvent(
            5,
            "node.completed",
            {
                "node": "coding_agent",
                "agent": "coding_agent",
                "iterations": 2,
                "usage": {"tokens_used": 640},
            },
            t0 + timedelta(seconds=4),
        ),
    ]
    trace = build_run_trace(uuid4(), "succeeded", events)
    assert trace["total_events"] == 5
    assert trace["total_tokens"] == 640
    assert len(trace["node_spans"]) == 1
    assert trace["node_spans"][0]["duration_ms"] == 4000
    assert trace["node_spans"][0]["iterations"] == 2
    assert trace["tool_summary"]["total_calls"] == 1
    assert trace["tool_summary"]["by_tool"]["workspace.edit_file"]["total_duration_ms"] == 35
    assert trace["governance"]["context_compactions"] == 1
    assert trace["governance"]["compacted_tokens_saved"] == 1200
    assert trace["governance"]["idempotent_skips"] == 1


# ── 6. Worker 终态 / 重复投递幂等守卫 ────────────────────────────


async def test_execute_run_idempotency_skips_terminal_and_running(monkeypatch) -> None:
    """应对 Outbox 至少一次投递：已终态或已启动的 Run 必须直接幂等跳过，不能重复调模型。"""
    from repoforge_core.runs.orm_models import RunStatus
    from repoforge_worker import runner as worker_runner

    class _FakeRun:
        def __init__(self, status: RunStatus) -> None:
            self.id = uuid4()
            self.status = status
            self.task_id = uuid4()

    class _FakeSession:
        def __init__(self, run_obj: _FakeRun) -> None:
            self._run = run_obj

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, model, pk):
            return self._run

    # 1. 已终态（SUCCEEDED）→ 直接跳过
    succeeded_run = _FakeRun(RunStatus.SUCCEEDED)
    monkeypatch.setattr(worker_runner, "AsyncSessionLocal", lambda: _FakeSession(succeeded_run))
    res1 = await worker_runner.execute_run(str(succeeded_run.id))
    assert res1["status"] == "already_terminal"

    # 2. 首次执行但已处于 RUNNING → 直接跳过（防止并发重跑）
    running_run = _FakeRun(RunStatus.RUNNING)
    monkeypatch.setattr(worker_runner, "AsyncSessionLocal", lambda: _FakeSession(running_run))
    res2 = await worker_runner.execute_run(str(running_run.id), resume_value=None)
    assert res2["status"] == "already_started"

    # 3. 恢复执行但不在 WAITING_APPROVAL → 直接跳过
    res3 = await worker_runner.execute_run(str(running_run.id), resume_value={"approved": True})
    assert res3["status"] == "not_waiting_approval"
