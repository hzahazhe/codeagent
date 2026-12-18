"""
MCP Server 测试 ───────────────────────────────────────────────

这些测试验证 `handle_request` 的协议行为，重点不是"能不能跑"，
而是几个容易出错的边界：

1. `initialize` 必须上报协议版本，否则客户端拒绝继续；
2. `tools/list` 的 schema 必须和内部工具的真实参数名一致
   （参数名写错 = 工具永远报 "参数不能为空"，而且不容易发现）；
3. 路径穿越必须被挡住，并且是以 `isError` 的形式返回，
   而不是让 server 抛异常崩掉；
4. 未知工具要给出错误内容，而不是静默成功。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from repoforge_repository_mcp.server import MCP_TO_INTERNAL, handle_request


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """造一个临时工作区，并把它设成 MCP 的根目录。"""
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "util.py").write_text("VALUE = 1\n", encoding="utf-8")

    monkeypatch.setenv("REPOFORGE_MCP_ROOT", str(tmp_path))
    monkeypatch.delenv("REPOFORGE_MCP_READ_ONLY", raising=False)
    return tmp_path


def _call(name: str, arguments: dict[str, object]) -> dict[str, object]:
    """发一次 tools/call，返回解析后的 content payload。"""
    response = handle_request(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert response["id"] == 7
    result = response["result"]
    payload = json.loads(result["content"][0]["text"])
    return {"payload": payload, "is_error": bool(result.get("isError"))}


def test_initialize_reports_protocol_version() -> None:
    response = handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert response["result"]["protocolVersion"]
    assert response["result"]["capabilities"]["tools"] == {}


def test_tools_list_schema_matches_internal_tools() -> None:
    """schema 里的每个工具都必须能在内部工具表里找到落点。"""
    response = handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = response["result"]["tools"]

    assert {t["name"] for t in tools} == set(MCP_TO_INTERNAL), (
        "tools/list 暴露的工具与映射表不一致——说明有工具没接实现，或者接了但没暴露"
    )

    # get_symbol 的真实参数叫 symbol，不是 symbol_id：
    # 如果 schema 写错名字，调用时永远拿不到参数。
    symbol_tool = next(t for t in tools if t["name"] == "get_symbol")
    assert "symbol" in symbol_tool["inputSchema"]["properties"]
    assert symbol_tool["inputSchema"]["required"] == ["symbol"]


def test_read_file_returns_numbered_content(workspace: Path) -> None:
    result = _call("read_file", {"path": "calc.py"})
    assert result["is_error"] is False
    assert "return a + b" in result["payload"]["content"]
    assert result["payload"]["total_lines"] == 2


def test_list_files_walks_directories(workspace: Path) -> None:
    result = _call("list_files", {"path": "."})
    assert result["is_error"] is False
    paths = {entry["path"] for entry in result["payload"]["entries"]}
    assert "calc.py" in paths
    assert any(p.startswith("pkg") for p in paths)


def test_search_code_finds_match(workspace: Path) -> None:
    result = _call("search_code", {"query": "def add"})
    assert result["is_error"] is False
    assert result["payload"]["count"] >= 1


def test_get_symbol_uses_symbol_name(workspace: Path) -> None:
    result = _call("get_symbol", {"symbol": "add"})
    assert result["is_error"] is False
    assert result["payload"]["count"] == 1


def test_path_escape_is_rejected_not_crashed(workspace: Path) -> None:
    """
    `../` 穿越必须被拒，且以 isError 返回。

    注意断言的是"错误内容"而不是 pytest.raises：
    server 不能因为一个坏参数就崩，否则 MCP 客户端只会看到连接断开。
    """
    result = _call("read_file", {"path": "../../etc/passwd"})
    assert result["is_error"] is True
    assert result["payload"]["ok"] is False
    assert result["payload"]["error"]


def test_unknown_tool_returns_error_content(workspace: Path) -> None:
    result = _call("definitely_not_a_tool", {})
    assert result["is_error"] is True
    assert "未知工具" in result["payload"]["error"]


def test_unknown_method_returns_jsonrpc_error() -> None:
    response = handle_request({"jsonrpc": "2.0", "id": 3, "method": "nope/nope"})
    assert response["error"]["code"] == -32601
