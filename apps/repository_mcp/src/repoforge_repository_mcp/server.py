"""
Repository MCP Server - 对外暴露受控的仓库读写能力（双传输模式：stdio + Streamable HTTP）

MCP (Model Context Protocol) 是标准化的 AI 工具与资源协议。
本模块实现 RepoForge 的生产级 Repository MCP Server，对标 Claude Code / Cursor / Codex 的
一线 MCP 服务端设计，提供受控代码查询、符号定位、差异对比、受控资源读取与沙箱测试能力。

提供的 Tools:
- search_code: 在仓库中搜索代码（自动过滤敏感文件路径）
- get_symbol: 获取符号信息（AST + 正则）
- read_file: 读取文件内容（经 PolicyEngine 拦截 .env / .git/config 等敏感目标）
- list_files: 列出仓库目录结构
- get_diff: 获取代码差异
- run_tests: 在沙箱中执行白名单测试（受 REPOFORGE_MCP_READ_ONLY 全局熔断约束）

提供的 Resources:
- resources/list: 枚举仓库内安全可读文件（URI 格式 `repo://<rel_path>`，自动剔除敏感文件）
- resources/read: 按 `repo://<rel_path>` 只读受控文件内容（复用 PolicyEngine + 路径容器检查）

## 关键架构设计：安全策略单一真相源（Single Source of Truth）

1. **统一策略门禁（PolicyEngine）**：
   所有 `tools/call` 与 `resources/read` 在真正触碰文件系统前，必须先经过 `PolicyEngine`
   统一裁决，彻底堵住外部 MCP 客户端读取 `.env` / `.git/config` / `.aws/credentials` / `.ssh/` 的漏洞；
2. **统一沙箱执行器（WorkspaceToolExecutor）**：
   所有路径容器检查（`resolve()` + `relative_to()`）与无 Shell 子进程测试执行复用核心层，
   不重复造安全轮子；
3. **双传输模式（stdio + Streamable HTTP）**：
   - `REPOFORGE_MCP_TRANSPORT=stdio`（默认）：供 Claude Desktop / Cursor / 本地子进程 Client 直接通过 stdin/stdout 通信；
   - `REPOFORGE_MCP_TRANSPORT=http`：供 Docker Compose 与远程 Agent 通过 `POST /mcp`（JSON-RPC 2.0）与 `GET /health` 通信，避免容器无 stdin 导致 CrashLoop。
"""

from __future__ import annotations  # 延迟解析类型注解，支持新式联合类型语法并避免前向引用报错

import asyncio  # 异步运行时，用于在同步 stdio 入口驱动异步工具协程
import json  # JSON 编解码库，用于解析 JSON-RPC 请求行及序列化响应体
import os  # 操作系统接口，用于读取 REPOFORGE_MCP_* 环境变量
import sys  # 标准流控制：stdin 读请求、stdout 写 JSON-RPC 响应、stderr 输出运行日志
from concurrent.futures import ThreadPoolExecutor  # 当已在运行中的事件循环（如 ASGI HTTP 服务）内执行时安全桥接协程
from pathlib import Path  # 跨平台路径解析工具，用于展开 ~ 并校验工作区根目录
from typing import Any  # 动态 JSON-RPC 负载字典的类型注解
from urllib.parse import unquote  # 解码 repo:// URI 中的百分号编码路径

# 直接复用核心层的统一工具执行器与安全策略引擎，确保整个平台的安全边界只有唯一一份真相源
from repoforge_core.tools.builtin import ToolError, WorkspaceToolExecutor
from repoforge_core.tools.policy import PolicyEngine, RiskLevel, default_policy

# MCP 协议规范版本号（客户端与服务端握手协商依据）
MCP_PROTOCOL_VERSION = "2024-11-05"
# MCP Server 名称与版本标识
MCP_SERVER_NAME = "repoforge-repository-mcp"
MCP_SERVER_VERSION = "0.2.0"

# MCP 工具名 → 内部工具名映射表（Adapter 适配层，解耦外部协议命名与内部命名空间）
MCP_TO_INTERNAL: dict[str, str] = {
    "search_code": "repository.search_code",  # 代码全文检索
    "get_symbol": "repository.get_symbol",  # 符号定义查询（AST + 正则）
    "read_file": "repository.read_file",  # 带行号的文件读取
    "list_files": "repository.get_structure",  # 目录树结构展示
    "get_diff": "repository.get_diff",  # 查看相对 Git 基准的代码差异
    "run_tests": "workspace.run_tests",  # 在白名单沙箱内运行测试
}

# 需要写/执行权限的工具集合（其余探查工具一律以 read_only=True 打开执行器，遵循最小权限原则）
WRITE_TOOLS: frozenset[str] = frozenset({"run_tests"})

# MCP 工具对应的风险等级映射（供 PolicyEngine 统一做参数级敏感路径检查与风险判定）
TOOL_RISK_LEVELS: dict[str, RiskLevel] = {
    "search_code": RiskLevel.READ,
    "get_symbol": RiskLevel.READ,
    "read_file": RiskLevel.READ,
    "list_files": RiskLevel.READ,
    "get_diff": RiskLevel.READ,
    "run_tests": RiskLevel.EXECUTE,
}

# `resources/list` 最多枚举的资源文件数上限，避免超大仓库一次响应撑爆上下文
MAX_LISTED_RESOURCES = 200


def _is_env_read_only() -> bool:
    """解析全局只读熔断环境变量 `REPOFORGE_MCP_READ_ONLY`（开启后连 run_tests 也禁止）。"""
    return os.environ.get("REPOFORGE_MCP_READ_ONLY", "0").strip().lower() not in {
        "",
        "0",
        "false",
        "no",
    }


def build_executor(read_only: bool = True) -> WorkspaceToolExecutor:
    """
    按环境变量创建受控工作区执行器。

    `REPOFORGE_MCP_ROOT` 未设置时默认当前目录（方便 `cd repo && repoforge-mcp`）；
    `REPOFORGE_MCP_READ_ONLY=1` 为全局只读熔断开关，开启后无视工具权限强制只读。
    """
    root = Path(os.environ.get("REPOFORGE_MCP_ROOT") or ".").expanduser().resolve()  # 解析规范绝对根目录
    if not root.is_dir():  # 启动或调用前校验根目录合法性，防止把文件或不存在路径当作工作区
        raise RuntimeError(f"REPOFORGE_MCP_ROOT 不是一个目录: {root}")
    return WorkspaceToolExecutor(root=root, read_only=read_only or _is_env_read_only())  # 逻辑或强制只读优先


def _policy_check_tool(
    tool_name: str,
    internal_name: str,
    arguments: dict[str, Any],
    *,
    policy: PolicyEngine | None = None,
) -> str | None:
    """
    在调用底层执行器前，经 `PolicyEngine` 执行统一安全校验。

    返回拒绝原因字符串（None 表示允许放行）：
    1. 拦截 `.env` / `.git/config` / `.git/hooks` / `.aws/credentials` / `.ssh/` / `..` / `~` 等敏感目标；
    2. 对 `run_tests` 的 `targets` 列表逐项检查，防止借测试目标参数探测受保护路径；
    3. 开启全局 `REPOFORGE_MCP_READ_ONLY=1` 时直接拒绝写/执行类工具。
    """
    engine = policy or default_policy()  # 默认采用保守只读放行策略
    risk = TOOL_RISK_LEVELS.get(tool_name, RiskLevel.EXECUTE)  # 未登记风险等级按最高执行风险兜底（Fail-Closed）

    # 1. 全局只读熔断优先拦截所有非 READ 工具（如 run_tests）
    if _is_env_read_only() and tool_name in WRITE_TOOLS:
        return f"当前 MCP Server 处于只读模式（REPOFORGE_MCP_READ_ONLY=1），拒绝执行 {tool_name}"

    # 2. 对 `run_tests` 的 targets 数组逐项做敏感路径检查（PolicyEngine 默认只扫标量路径键）
    if tool_name == "run_tests":
        targets = arguments.get("targets") or []
        if isinstance(targets, list):
            for t in targets:
                if isinstance(t, str) and engine._has_forbidden_target({"path": t}):
                    return f"测试目标路径命中安全禁止清单: {t}"

    # 3. 交给 PolicyEngine 统一评估黑名单与参数级敏感路径
    result = engine.evaluate(internal_name, risk, arguments)
    if result.denied:  # 命中黑名单或敏感路径直接拒绝
        return result.reason
    # 注意：对于 `run_tests`（EXECUTE 风险），MCP Server 本身只由已配置可信宿主触发，
    # 在未开启全局只读的前提下允许放行，敏感路径与白名单命令档案已在上文和沙箱中双重受控。
    return None


def _is_forbidden_rel_path(rel_path: str, policy: PolicyEngine | None = None) -> bool:
    """判断相对路径是否命中 `PolicyEngine` 敏感文件黑名单（用于过滤搜索结果与资源清单）。"""
    engine = policy or default_policy()
    return engine._has_forbidden_target({"path": rel_path})


def handle_request(request: Any) -> dict[str, Any]:
    """
    处理单条 MCP JSON-RPC 2.0 协议请求（纯同步入口，兼容 stdio 与测试直调）。

    支持方法：
    - `initialize`: 握手协商协议版本与服务端能力
    - `ping`: 健康探活
    - `notifications/*`: JSON-RPC 通知消息（无响应帧）
    - `tools/list` / `tools/call`: 工具发现与受控调用
    - `resources/list` / `resources/read`: 受控仓库文件资源发现与只读
    """
    # 防御性校验：按 JSON-RPC 2.0 规范，请求顶层必须是 JSON 对象（dict），否则返回 -32600 且绝不崩溃
    if not isinstance(request, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: 请求体必须是 JSON 对象"},
        }

    method = request.get("method", "")  # 提取 JSON-RPC 方法名
    has_id = "id" in request  # 区分“需要回复的 Request”与“不回复的 Notification”
    request_id = request.get("id")  # 原样保留客户端 ID（兼容 int / str / None）

    if not isinstance(method, str) or not method:  # 缺少合法 method 字段 -> -32600 Invalid Request
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32600, "message": "Invalid Request: 缺少合法 method 字段"},
        }

    # JSON-RPC 2.0 通知消息规范：任意 `notifications/*`（如 initialized / cancelled）一律静默不返回响应帧
    if method.startswith("notifications/") or (not has_id and method == "initialized"):
        return {}

    if method == "ping":  # MCP 标准探活方法
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "initialize":  # 协议握手
        return _handle_initialize(request_id)
    if method == "tools/list":  # 枚举受控工具 Schema
        return _handle_list_tools(request_id)
    if method == "tools/call":  # 执行受控工具调用
        return _handle_call_tool(request_id, request.get("params") or {})
    if method == "resources/list":  # 枚举安全可读的仓库文件资源
        return _handle_list_resources(request_id)
    if method == "resources/read":  # 读取指定 repo:// 资源内容
        return _handle_read_resource(request_id, request.get("params") or {})

    # 未实现的方法按 JSON-RPC 2.0 规范返回标准错误码 -32601（Method not found）
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _handle_initialize(request_id: Any) -> dict[str, Any]:
    """MCP 初始化握手：向客户端通告协议版本、服务身份与真实实现的能力集合。"""
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "serverInfo": {
                "name": MCP_SERVER_NAME,
                "version": MCP_SERVER_VERSION,
            },
            "capabilities": {
                "tools": {},  # 完整支持 tools/list 与 tools/call
                "resources": {},  # 完整支持 resources/list 与 resources/read
            },
        },
    }


def _handle_list_tools(request_id: Any) -> dict[str, Any]:
    """返回所有可用工具的 Schema（带 MCP 2024-11-05 annotations 提示只读/破坏性属性）。"""
    tools = [
        {
            "name": "search_code",
            "description": "在仓库中搜索代码（按内容匹配，返回文件名与行号，自动过滤敏感文件）",
            "annotations": {"readOnlyHint": True, "destructiveHint": False},  # 供一线 MCP Client 识别只读属性
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词"},
                    "glob": {
                        "type": "string",
                        "default": "*",
                        "description": "限定文件范围，例如 *.py",
                    },
                    "limit": {"type": "integer", "default": 50, "description": "返回结果数上限"},
                },
                "required": ["query"],
            },
        },
        {
            "name": "get_symbol",
            "description": "获取代码符号的详细信息（定义位置、签名、文档字符串）",
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
            "inputSchema": {
                "type": "object",
                "properties": {
                    # 用符号名而非数据库 UUID：外部 MCP 客户端只有源码符号名
                    "symbol": {"type": "string", "description": "符号名，例如 add / UserService"},
                    "path": {
                        "type": "string",
                        "default": ".",
                        "description": "在哪个目录下查找（默认整个工作区）",
                    },
                },
                "required": ["symbol"],
            },
        },
        {
            "name": "read_file",
            "description": "读取仓库中的文件内容（带行号，可指定行区间，禁止读取敏感凭证文件）",
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径（相对于工作区根目录）"},
                    "start_line": {"type": "integer", "default": 1},
                    "end_line": {"type": "integer", "default": 400},
                },
                "required": ["path"],
            },
        },
        {
            "name": "list_files",
            "description": "列出目录结构（缩进树 + 结构化条目）",
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "default": ".", "description": "起始路径"},
                    "max_depth": {"type": "integer", "default": 3},
                },
                "required": [],
            },
        },
        {
            "name": "get_diff",
            "description": "获取工作区相对 Git 基准的代码差异",
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "default": ".", "description": "只看某个子路径"},
                },
                "required": [],
            },
        },
        {
            "name": "run_tests",
            "description": "在沙箱化的工作区中执行测试（使用预配置的 command_profile 白名单）",
            "annotations": {"readOnlyHint": False, "destructiveHint": False},  # 显式标记非只读执行能力
            "inputSchema": {
                "type": "object",
                "properties": {
                    "command_profile": {
                        "type": "string",
                        "default": "pytest",
                        "description": "预配置的命令档案：pytest / unittest / npm-test / make-test",
                    },
                    "targets": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "测试目标文件或目录",
                    },
                },
                "required": [],
            },
        },
    ]

    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {"tools": tools},
    }


def _handle_list_resources(request_id: Any) -> dict[str, Any]:
    """
    实现 MCP `resources/list`：将仓库内安全可读源码文件暴露为 `repo://<rel_path>` 资源。

    自动通过 `PolicyEngine` 过滤 `.env` / `.git/config` / 私钥等敏感文件，绝不对外暴露秘密。
    """
    try:
        executor = build_executor(read_only=True)  # 资源列举恒定只读
        policy = default_policy()
        resources: list[dict[str, Any]] = []
        for path in executor._iter_files("*", max_files=MAX_LISTED_RESOURCES * 2):
            rel = executor._rel(path)
            if _is_forbidden_rel_path(rel, policy):  # 过滤掉任何敏感文件
                continue
            resources.append(
                {
                    "uri": f"repo://{rel}",  # 规范仓库资源 URI
                    "name": rel,  # 人类可读资源名
                    "mimeType": "text/plain",  # 源码文本 MIME
                }
            )
            if len(resources) >= MAX_LISTED_RESOURCES:  # 控流防止单次枚举过大
                break
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"resources": resources},
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32603, "message": f"列举资源失败: {exc}"},
        }


def _handle_read_resource(request_id: Any, params: Any) -> dict[str, Any]:
    """
    实现 MCP `resources/read`：按 `repo://<rel_path>` 只读受控文件内容。

    同样强制经过 `PolicyEngine` 与 `WorkspaceToolExecutor._resolve()` 双重防线校验。
    """
    if not isinstance(params, dict):  # 参数类型校验
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32602, "message": "Invalid params: params 必须是对象"},
        }
    uri = str(params.get("uri") or "").strip()  # 提取资源 URI
    if not uri.startswith("repo://"):  # 只接受本 Server 声明的 repo:// 协议，拒绝 file:///etc/passwd 等任意 URI
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32602, "message": f"不支持的资源 URI 协议: {uri}"},
        }
    rel_path = unquote(uri[len("repo://") :]).lstrip("/")  # 提取并解码相对路径
    if not rel_path:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32602, "message": "资源路径不能为空"},
        }

    # 第一道防线：PolicyEngine 统一拦截敏感文件与 ../ 穿越
    denied_reason = _policy_check_tool("read_file", "repository.read_file", {"path": rel_path})
    if denied_reason is not None:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32602, "message": f"策略拒绝读取资源: {denied_reason}"},
        }

    # 第二道防线：复用只读 WorkspaceToolExecutor 执行物理容器检查与文件读取
    try:
        executor = build_executor(read_only=True)
        path = executor._resolve(rel_path)
        if not path.is_file():
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32602, "message": f"资源不存在: {uri}"},
            }
        text = executor._read_text(path)
    except ToolError as exc:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32602, "message": str(exc)},
        }

    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "text/plain",
                    "text": text,
                }
            ]
        },
    }


def _handle_call_tool(request_id: Any, params: Any) -> dict[str, Any]:
    """
    执行工具调用（经过 `PolicyEngine` 统一安检 + `WorkspaceToolExecutor` 沙箱执行）。

    错误处理策略：业务级失败（未知工具、策略拒绝、文件不存在、测试失败）均以 MCP 规范的
    `isError: true` 返回，让 LLM 能直接观察原因并自我纠错，而不视为 JSON-RPC 协议崩溃。
    """
    if not isinstance(params, dict):  # 防止 params 不是对象时抛 AttributeError
        return _error_result(request_id, "params 必须是对象")

    tool_name = params.get("name", "")  # 提取外部请求调用的 MCP 工具名
    arguments = params.get("arguments") or {}  # 提取参数对象；未传或为 None 时归一化为空 dict

    # 白名单映射表翻译工具名，拦截未暴露的内部写工具
    internal = MCP_TO_INTERNAL.get(tool_name)
    if internal is None:
        return _error_result(request_id, f"未知工具: {tool_name}")

    if not isinstance(arguments, dict):  # 防御性类型校验
        return _error_result(request_id, "arguments 必须是对象")

    # ── 第一道安全防线：PolicyEngine 统一拦截敏感路径与全局只读开关 ──
    denied_reason = _policy_check_tool(tool_name, internal, arguments)
    if denied_reason is not None:
        return _content_result(
            request_id,
            {"ok": False, "error": f"策略拒绝执行 {tool_name}: {denied_reason}"},
            is_error=True,
        )

    # ── 第二道安全防线：WorkspaceToolExecutor 沙箱执行 ──────────────
    try:
        executor = build_executor(read_only=tool_name not in WRITE_TOOLS)
        envelope = _run(executor(internal, dict(arguments)))
    except ToolError as exc:
        return _content_result(request_id, {"ok": False, "error": str(exc)}, is_error=True)
    except Exception as exc:  # noqa: BLE001 - MCP 边界必须兜住所有异常
        return _content_result(request_id, {"ok": False, "error": repr(exc)}, is_error=True)

    if not isinstance(envelope, dict):
        return _content_result(request_id, {"ok": False, "error": "工具返回了非对象结果"}, True)

    if envelope.get("ok"):
        data = envelope.get("data")
        payload = data if isinstance(data, dict) else {"result": data}
        # 纵深防御：对 search_code / list_files 返回的条目再过滤一次敏感路径，杜绝密钥通过全文搜索侧漏
        policy = default_policy()
        if tool_name == "search_code" and isinstance(payload.get("matches"), list):
            safe_matches = [
                m
                for m in payload["matches"]
                if not _is_forbidden_rel_path(str(m.get("path") or ""), policy)
            ]
            payload = {**payload, "matches": safe_matches, "count": len(safe_matches)}
        elif tool_name == "list_files" and isinstance(payload.get("entries"), list):
            safe_entries = [
                e
                for e in payload["entries"]
                if not _is_forbidden_rel_path(str(e.get("path") or ""), policy)
            ]
            payload = {**payload, "entries": safe_entries}
        return _content_result(request_id, payload)

    return _content_result(
        request_id,
        {"ok": False, "error": envelope.get("error") or "工具执行失败"},
        is_error=True,
    )


def _run(coro: Any) -> Any:
    """
    安全运行异步协程（同时兼容同步 stdio 主循环与已在事件循环内的 ASGI HTTP 服务）。

    - 同步环境：直接 `asyncio.run(coro)`；
    - 已有运行中事件循环（如 FastAPI/Starlette 内部同步调用）：在独立工作线程跑事件循环避免 RuntimeError。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(coro)).result()


def _content_result(
    request_id: Any, payload: dict[str, Any], *, is_error: bool = False
) -> dict[str, Any]:
    """把工具返回的 dict 包成 MCP 的标准 `content` 结构。"""
    result: dict[str, Any] = {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
    }
    if is_error:
        result["isError"] = True
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error_result(request_id: Any, message: str) -> dict[str, Any]:
    """快捷构造业务错误类型的 MCP content 响应。"""
    return _content_result(request_id, {"ok": False, "error": message}, is_error=True)


# ═════════════════════════════════════════════════════════════════
# Streamable HTTP 传输层（供 Docker Compose 与远程 MCP Client 使用）
# ═════════════════════════════════════════════════════════════════


def create_http_app() -> Any:
    """
    构造基于 Starlette 的 Streamable HTTP MCP ASGI 应用（避免 FastAPI 在延迟注解下对局部导入 Request 的反射冲突）。

    端点设计（对齐 MCP Streamable HTTP 规范）：
    - `GET /health`：容器健康检查探针（Docker Compose / K8s Readiness）；
    - `POST /mcp`：接收 JSON-RPC 2.0 请求，Notification 返回 202 Accepted，普通请求返回 200 JSON。
    """
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    async def health(request: Any) -> Response:
        """容器与负载均衡健康检查探针。"""
        _ = request
        root = Path(os.environ.get("REPOFORGE_MCP_ROOT") or ".").expanduser().resolve()
        return JSONResponse(
            {
                "status": "ok" if root.is_dir() else "degraded",
                "service": MCP_SERVER_NAME,
                "version": MCP_SERVER_VERSION,
                "transport": "streamable_http",
                "root": str(root),
                "read_only": _is_env_read_only(),
            }
        )

    async def mcp_endpoint(request: Any) -> Response:
        """Streamable HTTP JSON-RPC 2.0 统一入口。"""
        try:
            body = await request.json()  # 解析请求体 JSON
        except Exception as exc:  # noqa: BLE001 - 非法 JSON 返回标准 -32700 Parse error
            return JSONResponse(
                status_code=400,
                content={
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                },
            )

        # 在线程池中执行同步 handle_request，避免子进程阻塞 ASGI 主事件循环
        response_payload = await asyncio.to_thread(handle_request, body)
        if not response_payload:  # JSON-RPC 通知消息无响应体，返回 202 Accepted
            return Response(status_code=202)
        return JSONResponse(status_code=200, content=response_payload)

    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/mcp", mcp_endpoint, methods=["POST"]),
        ]
    )


def _run_stdio() -> None:
    """
    stdio 模式主循环（默认模式，供本地 Claude Desktop / Cursor / StdioMCPClient 使用）。

    ⚠️ stdout 只能出现合法的单行 JSON-RPC 响应，任何日志必须打到 stderr，
    且每行输出必须 `flush=True` 防止管道缓冲死锁。
    """
    root = os.environ.get("REPOFORGE_MCP_ROOT") or "."
    print(f"RepoForge Repository MCP Server v{MCP_SERVER_VERSION} (root={root})", file=sys.stderr)
    print("Ready to accept requests via stdio", file=sys.stderr)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError as e:
            _emit(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {e}"},
                }
            )
            continue

        try:
            response = handle_request(request)
        except Exception as exc:  # noqa: BLE001 - 单次异常绝不杀掉长驻 Server 进程
            req_id = request.get("id") if isinstance(request, dict) else None  # 安全提取 id 防二次崩坏
            print(f"handle_request 失败: {exc!r}", file=sys.stderr)
            _emit(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": f"Internal error: {exc}"},
                }
            )
            continue

        if response:  # Notification 返回空 dict，不输出任何响应帧
            _emit(response)


def _run_http() -> None:
    """Streamable HTTP 模式入口（供 Docker Compose / 远程跨节点调用使用）。"""
    import uvicorn

    host = os.environ.get("REPOFORGE_REPOSITORY_MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("REPOFORGE_REPOSITORY_MCP_PORT", "5100"))
    uvicorn.run(create_http_app(), host=host, port=port, log_level="info")


def main() -> None:
    """按环境变量 `REPOFORGE_MCP_TRANSPORT`（stdio | http）选择启动模式。"""
    transport = os.environ.get("REPOFORGE_MCP_TRANSPORT", "stdio").strip().lower()
    if transport in {"http", "streamable_http", "streamable-http"}:
        _run_http()
    else:
        _run_stdio()


def _emit(payload: dict[str, Any]) -> None:
    """输出一行 JSON 到 stdout（MCP stdio 传输格式，强制 flush 防止管道死锁）。"""
    print(json.dumps(payload, ensure_ascii=False), flush=True)


if __name__ == "__main__":  # 允许通过 `python -m repoforge_repository_mcp.server` 启动 MCP 服务
    main()
