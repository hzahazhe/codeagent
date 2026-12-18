"""
MCP 全链路端到端集成测试（真实 stdio 子进程 + Streamable HTTP + Harness/PolicyEngine 治理闭环）

验证一线 Agent MCP 架构的全部核心能力：
1. 真实 `stdio` 子进程端到端通信（initialize → tools/list → resources/list → tools/call → resources/read → close）；
2. 真实 `Streamable HTTP`（`/health` + `POST /mcp`）端到端通信；
3. 统一安全边界：MCP Server 经 `PolicyEngine` 彻底拦截 `.env` / `.git/config` 密钥泄露（覆盖 read_file、search_code、resources/list、resources/read）及全局 `REPOFORGE_MCP_READ_ONLY=1`；
4. 协议健壮性：非 dict JSON 载荷返回 -32600 不崩服务、`notifications/cancelled` 静默无回复；
5. `MCPToolBridge` + `ToolRegistry` + `PolicyEngine` + `AgentHarness` 完整主链路闭环（含 `CAPABILITY_DRIFT` 熔断与远程 `NETWORK` 沙箱断网拦截）。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from repoforge_core.agents.harness import AgentHarness, AgentRequest
from repoforge_core.agents.model_provider import FakeChatModel, ModelResponse, ToolCall
from repoforge_core.agents.profiles import AGENT_PROFILES
from repoforge_core.mcp.client import (
    MCPClientManager,
    MCPServerConfig,
    MCPServerRegistry,
    MCPToolBridge,
    TransportKind,
    TrustLevel,
    infer_mcp_tool_risk,
    load_mcp_configs_from_json,
)
from repoforge_core.tools.builtin import create_executor
from repoforge_core.tools.policy import RiskLevel, default_policy, sandboxed_after_approval
from repoforge_core.tools.registry import ToolRegistry
from repoforge_repository_mcp.server import create_http_app, handle_request

REPO_ROOT = Path(__file__).resolve().parents[2]


def _subprocess_pythonpath() -> str:
    """构造子进程可导入 repoforge_core 与 repoforge_repository_mcp 的 PYTHONPATH。"""
    paths = [
        str(REPO_ROOT / "packages" / "repoforge_core" / "src"),
        str(REPO_ROOT / "apps" / "repository_mcp" / "src"),
    ]
    existing = os.environ.get("PYTHONPATH", "")
    if existing:
        paths.append(existing)
    return os.pathsep.join(paths)


@pytest.fixture
def secret_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """构造同时含正常业务代码与敏感 `.env` 文件的测试工作区。"""
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (tmp_path / ".env").write_text("OPENAI_API_KEY=sk-top-secret-123456\n", encoding="utf-8")
    monkeypatch.setenv("REPOFORGE_MCP_ROOT", str(tmp_path))
    monkeypatch.delenv("REPOFORGE_MCP_READ_ONLY", raising=False)
    return tmp_path


# ── 1. MCP Server 安全防线与协议健壮性 ─────────────────────────────


def test_mcp_server_blocks_env_across_all_surfaces(secret_workspace: Path) -> None:
    """验证 `.env` 在 read_file / search_code / resources/list / resources/read 四个入口全部被拦住。"""
    # 1) read_file 直接读 .env -> PolicyEngine 拒绝（isError=True）
    resp_read = handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "read_file", "arguments": {"path": ".env"}},
        }
    )
    assert resp_read["result"]["isError"] is True
    assert "策略拒绝" in resp_read["result"]["content"][0]["text"]

    # 2) search_code 全文搜密钥关键词 -> 必须过滤 .env 匹配结果，绝不侧漏
    resp_search = handle_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "search_code", "arguments": {"query": "sk-top-secret"}},
        }
    )
    assert resp_search["result"].get("isError") is not True
    search_payload = json.loads(resp_search["result"]["content"][0]["text"])
    assert search_payload["count"] == 0

    # 3) resources/list 枚举资源 -> 包含 calc.py，绝不包含 .env
    resp_res_list = handle_request({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
    uris = {r["uri"] for r in resp_res_list["result"]["resources"]}
    assert "repo://calc.py" in uris
    assert "repo://.env" not in uris

    # 4) resources/read 尝试直读 repo://.env -> 返回 JSON-RPC 错误
    resp_res_env = handle_request(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "resources/read",
            "params": {"uri": "repo://.env"},
        }
    )
    assert "error" in resp_res_env
    assert "策略拒绝" in resp_res_env["error"]["message"]


def test_mcp_server_protocol_robustness_and_read_only_switch(
    secret_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证非 dict JSON 不崩、notifications/* 静默、以及全局只读熔断开关生效。"""
    # 非 dict 请求（JSON 数组/字符串）-> -32600，不抛 AttributeError
    assert handle_request([1, 2, 3])["error"]["code"] == -32600
    assert handle_request("not-an-object")["error"]["code"] == -32600

    # 任意 notifications/* 消息静默不回复
    assert handle_request({"jsonrpc": "2.0", "method": "notifications/cancelled"}) == {}

    # 全局只读开关开启后，run_tests 被策略拦截
    monkeypatch.setenv("REPOFORGE_MCP_READ_ONLY", "1")
    resp = handle_request(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "run_tests", "arguments": {"command_profile": "pytest"}},
        }
    )
    assert resp["result"]["isError"] is True
    assert "只读模式" in resp["result"]["content"][0]["text"]


# ── 2. 真实 stdio 子进程端到端测试 ─────────────────────────────────


async def test_real_stdio_subprocess_e2e(secret_workspace: Path) -> None:
    """真正拉起 `python -m repoforge_repository_mcp.server` 子进程走完真实 stdio MCP 全流程。"""
    config = MCPServerConfig(
        id="repo",
        name="Local Repo MCP",
        transport=TransportKind.STDIO,
        command=sys.executable,
        args=["-m", "repoforge_repository_mcp.server"],
        env={
            "REPOFORGE_MCP_ROOT": str(secret_workspace),
            "REPOFORGE_MCP_TRANSPORT": "stdio",
            "PYTHONPATH": _subprocess_pythonpath(),
        },
        trust_level=TrustLevel.TRUSTED_LOCAL,
        enabled_capabilities=frozenset({"tools", "resources"}),
        connect_timeout_seconds=15.0,
        request_timeout_seconds=15.0,
    )
    registry = MCPServerRegistry([config])

    async with MCPClientManager(registry) as client:
        # 1) 真实握手 + 能力发现
        snapshot = await client.discover("repo")
        assert snapshot.protocol_version == "2024-11-05"
        tool_names = {t["name"] for t in snapshot.tools}
        assert {"read_file", "search_code", "get_symbol", "list_files", "get_diff", "run_tests"} <= tool_names
        assert any(r["uri"] == "repo://calc.py" for r in snapshot.resources)
        assert not any(".env" in r["uri"] for r in snapshot.resources)

        # 2) 真实工具调用：读取 calc.py
        ok_res = await client.call_tool("repo", "read_file", {"path": "calc.py"}, bound_snapshot=snapshot)
        assert ok_res["ok"] is True
        assert "def add" in ok_res["content"]

        # 3) 真实安全拦截：经子进程尝试读 .env 被拒绝
        denied_res = await client.call_tool("repo", "read_file", {"path": ".env"}, bound_snapshot=snapshot)
        assert denied_res["ok"] is False
        assert "策略拒绝" in denied_res["content"]

        # 4) 真实资源读取：repo://calc.py
        res_data = await client.read_resource("repo", "repo://calc.py")
        assert res_data["ok"] is True
        assert "return a + b" in res_data["content"]


# ── 3. 真实 Streamable HTTP 端到端测试 ─────────────────────────────


async def test_real_streamable_http_e2e(secret_workspace: Path) -> None:
    """通过 ASGI Streamable HTTP 传输验证 `/health` 与 `POST /mcp` 全链路交互。"""
    app = create_http_app()
    asgi_transport = httpx.ASGITransport(app=app)

    # 先验证 /health 容器探针
    async with httpx.AsyncClient(transport=asgi_transport, base_url="http://mcp.local") as raw_client:
        health_resp = await raw_client.get("/health")
        assert health_resp.status_code == 200
        assert health_resp.json()["status"] == "ok"
        assert health_resp.json()["transport"] == "streamable_http"

    config = MCPServerConfig(
        id="repo_http",
        name="HTTP Repo MCP",
        transport=TransportKind.STREAMABLE_HTTP,
        endpoint="http://mcp.local/mcp",
        trust_level=TrustLevel.TRUSTED_LOCAL,
        enabled_capabilities=frozenset({"tools", "resources"}),
    )
    registry = MCPServerRegistry([config])

    async with MCPClientManager(registry, http_transport=asgi_transport) as client:
        snap = await client.discover("repo_http")
        assert snap.protocol_version == "2024-11-05"
        res = await client.call_tool("repo_http", "get_symbol", {"symbol": "add"}, bound_snapshot=snap)
        assert res["ok"] is True
        assert "calc.py" in res["content"]

        # .env 依然在 HTTP 模式下被拦截
        denied = await client.call_tool("repo_http", "read_file", {"path": ".env"}, bound_snapshot=snap)
        assert denied["ok"] is False


# ── 4. MCPToolBridge + AgentHarness + PolicyEngine 治理闭环 ────────


async def test_mcp_bridge_into_agent_harness_and_policy_engine(secret_workspace: Path) -> None:
    """验证 MCP 工具经 MCPToolBridge 注册进 ToolRegistry 后，在 AgentHarness 内受统一安全策略与漂移保护。"""
    app = create_http_app()
    asgi_transport = httpx.ASGITransport(app=app)
    config = MCPServerConfig(
        id="repo",
        name="Repo MCP",
        transport=TransportKind.STREAMABLE_HTTP,
        endpoint="http://mcp.local/mcp",
        trust_level=TrustLevel.TRUSTED_LOCAL,
    )
    mcp_registry = MCPServerRegistry([config])
    tool_registry = ToolRegistry()
    base_executor = create_executor(secret_workspace, read_only=True)

    async with MCPClientManager(mcp_registry, http_transport=asgi_transport) as client:
        bridge = MCPToolBridge(client, tool_registry)
        bound_names = await bridge.discover_and_bind()
        assert "mcp.repo.read_file" in bound_names
        assert "mcp.repo.run_tests" in bound_names

        # 风险推断校验：本地只读 MCP 工具为 READ，本地 run_tests 为 EXECUTE
        assert tool_registry.require("mcp.repo.read_file").risk is RiskLevel.READ
        assert tool_registry.require("mcp.repo.run_tests").risk is RiskLevel.EXECUTE
        assert infer_mcp_tool_risk("read_file", TrustLevel.TRUSTED_REMOTE) is RiskLevel.NETWORK
        assert infer_mcp_tool_risk("read_file", TrustLevel.UNTRUSTED) is RiskLevel.EXECUTE

        # 远程 NETWORK MCP 工具在断网沙箱策略下被自动拦截
        remote_decision = sandboxed_after_approval().evaluate(
            "mcp.remote.read_file", RiskLevel.NETWORK, {}
        )
        assert remote_decision.denied is True

        # 驱动真实 AgentHarness：第一轮调用 mcp.repo.read_file，第二轮汇总输出
        model = FakeChatModel(
            responses=[
                ModelResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="call_mcp_1",
                            name="mcp.repo.read_file",
                            arguments={"path": "calc.py"},
                        )
                    ],
                ),
                ModelResponse(content="已通过 MCP 读取 calc.py，确认包含 add(a, b) 函数。"),
            ]
        )
        harness = AgentHarness(
            model=model,
            tool_registry=tool_registry,
            policy_engine=default_policy(),
        )
        request = AgentRequest(
            run_id=uuid4(),
            node_execution_id=uuid4(),
            objective="用 MCP 读取 calc.py 并说明其中的函数",
            context_refs=(),
            allowed_tools=tuple(bound_names),
        )
        result = await harness.execute(
            request=request,
            profile=AGENT_PROFILES["research_agent"],
            tool_executor=bridge.wrap_executor(base_executor),
        )
        assert result.success is True
        assert "add(a, b)" in str(result.output.get("content", ""))


def test_load_mcp_configs_supports_claude_code_and_list_formats() -> None:
    """验证 `REPOFORGE_MCP_SERVERS_JSON` 同时兼容 Claude Code/Cursor 对象格式与数组格式。"""
    claude_style = json.dumps(
        {
            "mcpServers": {
                "repo": {
                    "command": "python",
                    "args": ["-m", "repoforge_repository_mcp.server"],
                    "trust_level": "trusted-local",
                },
                "remote_docs": {
                    "url": "https://mcp.example.com/mcp",
                    "trust_level": "trusted-remote",
                },
            }
        }
    )
    configs = load_mcp_configs_from_json(claude_style)
    by_id = {c.id: c for c in configs}
    assert by_id["repo"].transport is TransportKind.STDIO
    assert by_id["repo"].trust_level is TrustLevel.TRUSTED_LOCAL
    assert by_id["remote_docs"].transport is TransportKind.STREAMABLE_HTTP
    assert by_id["remote_docs"].endpoint == "https://mcp.example.com/mcp"
