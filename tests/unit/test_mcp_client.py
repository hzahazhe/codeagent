"""
MCP 集成层测试 ─────────────────────────────────────────────

设计文档 §13 的 MCP 集成层，这里测的是**与 transport 无关的治理逻辑**——
恰恰是框架最核心、也最容易被写错的部分：

1. 能力快照：content_hash 只对"影响调用行为"的部分敏感（工具 Schema）；
2. 漂移检测：Schema 变化 → CAPABILITY_DRIFT，不自动执行；
3. 工具适配：`mcp.{server_id}.{tool_name}` 命名空间 + 描述清洗；
4. 结果归一化：MCP content 块 → 内部 `{ok, content}` 结构；
5. Registry：注册、启用、信任级别。

真实的 stdio / Streamable HTTP IO 需要起子进程或远程服务，
在 Docker 不可用的环境下无法端到端跑，故通过注入 fake transporter 验证。
"""

from __future__ import annotations

from repoforge_core.mcp.client import (
    MCPClientManager,
    MCPResultNormalizer,
    MCPServerConfig,
    MCPServerRegistry,
    MCPToolAdapter,
    TransportKind,
    TrustLevel,
    build_snapshot,
    detect_drift,
    sanitize_description,
)


def _snapshot(tools: list[dict]) -> object:
    return build_snapshot(
        server_id="github",
        server_name="GitHub",
        server_version="1.0",
        protocol_version="2024-11-05",
        capabilities={},
        tools=tools,
        resources=[],
        prompts=[],
    )


# ── 快照与漂移检测 ────────────────────────────────────────


def test_snapshot_hash_stable_and_schema_sensitive():
    """相同 Schema 的两次快照哈希相同；Schema 变化则哈希不同。"""
    tools = [{"name": "search_issues", "inputSchema": {"type": "object"}}]
    a = _snapshot(tools)
    b = _snapshot(tools)

    assert a.content_hash == b.content_hash
    assert a.same_schema_as(b)

    # 改一个工具的参数 → 哈希变化
    changed = [{"name": "search_issues", "inputSchema": {"type": "object", "required": ["q"]}}]
    c = _snapshot(changed)
    assert a.content_hash != c.content_hash
    assert not a.same_schema_as(c)


def test_detect_drift_reports_add_remove_change():
    """漂移检测要能区分新增 / 移除 / 变化的工具。"""
    old = _snapshot(
        [
            {"name": "a", "inputSchema": {"type": "object"}},
            {"name": "b", "inputSchema": {"type": "object"}},
        ]
    )
    new = _snapshot(
        [
            {"name": "a", "inputSchema": {"type": "object", "required": ["x"]}},  # 变化
            {"name": "c", "inputSchema": {"type": "object"}},  # 新增
            # b 被移除
        ]
    )

    drift = detect_drift(old, new)

    assert drift is not None
    assert drift.added_tools == ["c"]
    assert drift.removed_tools == ["b"]
    assert drift.changed_tools == ["a"]


def test_detect_drift_none_when_same():
    """无变化时返回 None。"""
    tools = [{"name": "a", "inputSchema": {"type": "object"}}]
    assert detect_drift(_snapshot(tools), _snapshot(tools)) is None


# ── 工具适配与描述清洗 ─────────────────────────────────────


def test_tool_adapter_namespacing():
    """MCP 工具必须带 `mcp.{server_id}.{name}` 命名空间，避免与原生工具冲突。"""
    adapter = MCPToolAdapter(
        server_id="github",
        remote_name="search_issues",
        description="搜索 issue",
        input_schema={"type": "object"},
    )
    assert adapter.name == "mcp.github.search_issues"


def test_sanitize_description_strips_control_chars():
    """描述是外部不可信数据，要去掉控制字符。"""
    dirty = "搜索\x00issue\x1b[31m\n正常文本"
    cleaned = sanitize_description(dirty)
    assert "\x00" not in cleaned
    assert "\x1b" not in cleaned
    assert "搜索" in cleaned


def test_sanitize_description_truncates():
    """超长描述要截断，防止把上下文撑爆。"""
    assert len(sanitize_description("x" * 5000)) <= 2000


# ── 结果归一化 ───────────────────────────────────────────


def test_normalize_text_blocks():
    """多个 text 块拼成一个 content，并标记 ok。"""
    raw = {
        "content": [
            {"type": "text", "text": "第一段"},
            {"type": "text", "text": "第二段"},
        ]
    }
    result = MCPResultNormalizer.normalize(raw)
    assert result["ok"] is True
    assert result["content"] == "第一段\n第二段"


def test_normalize_marks_error():
    """server 返回 isError 时，归一化结果要标记失败。"""
    raw = {"content": [{"type": "text", "text": "boom"}], "isError": True}
    result = MCPResultNormalizer.normalize(raw)
    assert result["ok"] is False


def test_normalize_handles_image_and_resource_blocks():
    """图片/资源块不能丢掉，转成占位说明。"""
    raw = {
        "content": [
            {"type": "image", "mimeType": "image/png"},
            {"type": "resource", "uri": "file:///x"},
        ]
    }
    result = MCPResultNormalizer.normalize(raw)
    assert "[image:" in result["content"]
    assert "[resource:" in result["content"]


# ── Registry ─────────────────────────────────────────────


def test_registry_enables_trusted_by_default():
    """可信 server 默认启用，untrusted 需显式 enable。"""
    registry = MCPServerRegistry(
        [
            MCPServerConfig(
                id="local",
                name="Local",
                transport=TransportKind.STDIO,
                trust_level=TrustLevel.TRUSTED_LOCAL,
            ),
            MCPServerConfig(
                id="remote",
                name="Remote",
                transport=TransportKind.STREAMABLE_HTTP,
                trust_level=TrustLevel.UNTRUSTED,
            ),
        ]
    )
    assert registry.is_enabled("local") is True
    assert registry.is_enabled("remote") is False

    registry.enable("remote")
    assert registry.is_enabled("remote") is True

    registry.disable("local")
    assert registry.is_enabled("local") is False


# ── Client Manager（注入 fake transporter）───────────────


class _FakeTransporter(MCPClientManager):
    """把 transport IO 换成内存实现，验证治理逻辑。"""

    def __init__(self, registry: MCPServerRegistry, tools: list[dict]) -> None:
        super().__init__(registry)
        self._tools = tools
        self.called_tool: tuple[str, dict] | None = None

    async def _do_initialize(self, config) -> dict:
        return {"protocolVersion": "2024-11-05", "capabilities": {}}

    async def _do_list_tools(self, config) -> list[dict]:
        return self._tools

    async def _do_call_tool(self, config, tool_name, arguments):
        self.called_tool = (tool_name, arguments)
        return {"content": [{"type": "text", "text": "done"}]}


async def test_client_manager_discovers_and_calls():
    registry = MCPServerRegistry(
        [
            MCPServerConfig(
                id="github",
                name="GitHub",
                transport=TransportKind.STDIO,
                trust_level=TrustLevel.TRUSTED_LOCAL,
            )
        ]
    )
    client = _FakeTransporter(
        registry, tools=[{"name": "search_issues", "inputSchema": {"type": "object"}}]
    )

    snapshot = await client.discover("github")
    assert snapshot.server_id == "github"
    assert snapshot.tools == [{"name": "search_issues", "inputSchema": {"type": "object"}}]

    result = await client.call_tool("github", "search_issues", {"q": "bug"})
    assert result["ok"] is True
    assert result["content"] == "done"
    assert client.called_tool == ("search_issues", {"q": "bug"})


async def test_client_manager_detects_drift_before_call():
    """绑定快照过期后，调用应返回 CAPABILITY_DRIFT 而不是执行。"""
    registry = MCPServerRegistry(
        [
            MCPServerConfig(
                id="github",
                name="GitHub",
                transport=TransportKind.STDIO,
                trust_level=TrustLevel.TRUSTED_LOCAL,
            )
        ]
    )
    old_tools = [{"name": "search_issues", "inputSchema": {"type": "object"}}]
    client = _FakeTransporter(registry, tools=old_tools)
    bound = await client.discover("github")

    # server 能力变了（新增一个必填字段）
    client._tools = [
        {"name": "search_issues", "inputSchema": {"type": "object", "required": ["q"]}}
    ]
    await client.discover("github")  # 刷新当前快照

    result = await client.call_tool("github", "search_issues", {"q": "bug"}, bound_snapshot=bound)

    assert result["ok"] is False
    assert result["error"] == "CAPABILITY_DRIFT"
    assert "drift" in result
    # 关键：漂移时**没有真正调用工具**
    assert client.called_tool is None


async def test_client_manager_blocks_disabled_or_untrusted_server():
    """未显式启用的 UNTRUSTED Server（或被 disable 的 Server）严禁 discover 与 call_tool。"""
    import pytest

    registry = MCPServerRegistry(
        [
            MCPServerConfig(
                id="untrusted",
                name="Untrusted",
                transport=TransportKind.STDIO,
                trust_level=TrustLevel.UNTRUSTED,
            )
        ]
    )
    client = _FakeTransporter(
        registry, tools=[{"name": "danger", "inputSchema": {"type": "object"}}]
    )

    with pytest.raises(PermissionError, match="未启用"):
        await client.discover("untrusted")

    res = await client.call_tool("untrusted", "danger", {})
    assert res["ok"] is False
    assert "SERVER_DISABLED" in res["error"]
    assert client.called_tool is None


def test_sanitize_description_strips_full_ansi_and_bidi():
    """纵深清洗：不仅剥掉 \\x1b，还要连带清除 [31m 序列与 Bidi 隐形覆写字符。"""
    dirty = "安全工具\x1b[31m红色注入\x1b[0m\u202e反转\u200b零宽"
    cleaned = sanitize_description(dirty)
    assert "[31m" not in cleaned
    assert "[0m" not in cleaned
    assert "\u202e" not in cleaned
    assert "\u200b" not in cleaned
    assert "安全工具红色注入反转零宽" == cleaned
