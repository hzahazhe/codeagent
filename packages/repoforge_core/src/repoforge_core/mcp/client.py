"""
MCP 集成层（对标一线 Coding Agent：Claude Code / Cursor / Codex / Antigravity）────

MCP（Model Context Protocol）集成层负责把**外部 MCP Server** 暴露的能力
（Tools / Resources / Prompts）安全、可控、可重放地接入 RepoForge 运行时。

核心组件一览：
- `MCPServerConfig` / `MCPServerRegistry`：声明外部 Server 配置、信任级别与启停开关（默认 Fail-Closed）；
- `_StdioSession` / `_StreamableHttpSession`：零第三方 MCP SDK 依赖的真实双模传输层（子进程 NDJSON stdio + HTTP JSON-RPC 2.0）；
- `MCPClientManager`：长连接复用、能力协商、强制 `is_enabled` / `enabled_capabilities` / 超时门禁、不可变快照与 `close()` 生命周期管理；
- `MCPCapabilitySnapshot` / `detect_drift`：不可变能力快照 + 运行时 `CAPABILITY_DRIFT` 漂移熔断；
- `MCPToolAdapter` / `sanitize_description`：命名空间隔离（`mcp.{server_id}.{tool}`）+ ANSI/Bidi/控制字符纵深清洗；
- `MCPToolBridge`：将远端 MCP 工具一键桥接到 RepoForge 的 `ToolRegistry`、`PolicyEngine` 与 `AgentHarness` 执行链路。
"""

from __future__ import annotations  # 延迟求值类型注解，支持类内自引用与现代联合类型

import asyncio  # 异步子进程管理（stdio transport）、并发锁与超时控制（asyncio.timeout）
import hashlib  # 计算能力快照 SHA-256 内容指纹，用于精确检测 Schema 漂移
import json  # JSON-RPC 2.0 报文编解码与配置解析
import os  # 构造 stdio 子进程隔离环境变量
import re  # 预编译正则：彻底清除 ANSI 转义序列与 Trojan-Source Bidi 隐形控制字符
import time  # 单调时钟：统计单次 MCP 工具调用的毫秒耗时
from collections.abc import Awaitable, Callable  # 回调函数类型注解（鉴权解析器与底层工具执行器）
from dataclasses import dataclass, field  # 数据类装饰器及可变默认工厂
from datetime import UTC, datetime  # UTC 时间戳，记录能力快照发现时间
from enum import StrEnum  # Python 3.11+ 字符串枚举基类，直接兼容 JSON 序列化
from typing import Any  # 动态 JSON 数据结构类型注解

import httpx  # 异步 HTTP 客户端：用于 Streamable HTTP MCP 传输（并支持注入 ASGITransport 做无端口端到端测试）

from repoforge_core.tools.policy import RiskLevel  # 复用统一工具风险等级，使 MCP 工具走同一套 PolicyEngine 策略裁决
from repoforge_core.tools.registry import IdempotencyKind, ToolRegistry, ToolSpec  # 复用统一工具注册表

# 协议默认版本号（与 apps/repository_mcp/server.py 保持一致）
MCP_CLIENT_PROTOCOL_VERSION = "2024-11-05"

# 预编译安全清洗正则：
# 1) ANSI CSI 转义序列（例如 `\x1b[31m` 颜色控制码），避免仅删除 `\x1b` 后残留 `[31m` 噪声
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# 2) ANSI OSC 转义序列（例如终端标题/超链接注入 `\x1b]8;;...\x07`）
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
# 3) Unicode Bidi 方向覆写与零宽隐形字符（防范 Trojan-Source / 隐形 Prompt Injection）
_BIDI_AND_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")

# MCP 工具名启发式风险分类词缀（用于缺失 annotations 时做保守推断）
_READ_PREFIXES: tuple[str, ...] = ("read_", "get_", "list_", "search_", "find_", "query_", "fetch_", "describe_")
_EXEC_PREFIXES: tuple[str, ...] = ("run_", "exec_", "execute_", "shell_", "bash_", "cmd_", "eval_")


class TransportKind(StrEnum):
    """MCP 传输协议类型枚举。"""

    STDIO = "stdio"  # 本地子进程标准输入/输出（NDJSON 行分隔 JSON-RPC 2.0）
    STREAMABLE_HTTP = "streamable_http"  # 远程 HTTP JSON-RPC 2.0 端点（Docker / 跨主机部署）


class TrustLevel(StrEnum):
    """MCP Server 信任级别（遵循最小权限原则，决定默认启停状态与工具风险基线）。"""

    UNTRUSTED = "untrusted"  # 不可信：默认禁用，必须显式 enable()，且所有工具均要求人工审批
    TRUSTED_LOCAL = "trusted-local"  # 本地可信：默认启用，只读工具可放行，写/执行类仍需审批
    TRUSTED_REMOTE = "trusted-remote"  # 远程可信：默认启用，但工具风险至少为 NETWORK（沙箱断网策略下自动隔离）


@dataclass(frozen=True)  # 不可变配置对象，防止运行期被单个任务篡改
class MCPServerConfig:
    """
    单个外部 MCP Server 的声明式配置。

    - `transport=STDIO` 时使用 `command` / `args` / `env`；
    - `transport=STREAMABLE_HTTP` 时使用 `endpoint`；
    - 敏感鉴权凭据仅通过 `auth_profile_id` 间接引用，绝不明文落盘在普通配置中。
    """

    id: str  # Server 唯一标识（slug），例如 "repo" 或 "github"
    name: str  # 人类可读名称
    transport: TransportKind  # 传输模式（stdio / streamable_http）
    command: str | None = None  # stdio 模式启动命令（如 sys.executable / npx / uv）
    args: list[str] = field(default_factory=list)  # stdio 模式命令参数数组（严禁 shell 拼接）
    env: dict[str, str] = field(default_factory=dict)  # stdio 模式追加环境变量（如 REPOFORGE_MCP_ROOT）
    endpoint: str | None = None  # streamable_http 模式目标 URL（如 http://127.0.0.1:5100/mcp）
    auth_profile_id: str | None = None  # 鉴权配置引用 ID，运行期交由 auth_resolver 换取 Bearer Token
    trust_level: TrustLevel = TrustLevel.UNTRUSTED  # 信任级别，默认最严格 UNTRUSTED（Fail-Closed）
    enabled_capabilities: frozenset[str] = frozenset({"tools"})  # 启用的能力白名单（tools / resources / prompts）
    connect_timeout_seconds: float = 10.0  # 初始化握手超时（秒）
    request_timeout_seconds: float = 60.0  # 单次工具调用/列举超时（秒）

    @property
    def slug(self) -> str:
        """用于内部工具命名空间 `mcp.{slug}.{tool}` 的短标识。"""
        return self.id


@dataclass(frozen=True)
class MCPCapabilitySnapshot:
    """
    一次能力发现产出的不可变快照（绑定到单次 Run，支撑确定性重放与 Schema 漂移熔断）。
    """

    server_id: str  # 所属 MCP Server ID
    protocol_version: str  # 协商后的 MCP 协议版本
    server_name: str  # Server 名称
    server_version: str | None  # Server 版本号
    capabilities: dict[str, Any]  # Server 握手时声明的能力字典
    tools: list[dict[str, Any]]  # 规范排序后的工具定义列表
    resources: list[dict[str, Any]]  # 发现的资源列表
    prompts: list[dict[str, Any]]  # 发现的提示词模板列表
    content_hash: str  # 基于协议版本与工具 Schema 计算的确定性 SHA-256 哈希
    discovered_at: datetime = field(default_factory=lambda: datetime.now(UTC))  # 快照发现 UTC 时间
    expires_at: datetime | None = None  # 可选的快照过期时间

    def same_schema_as(self, other: MCPCapabilitySnapshot) -> bool:
        """快速判断两份快照的工具 Schema 是否完全一致。"""
        return self.content_hash == other.content_hash


@dataclass(frozen=True)
class CapabilityDrift:
    """能力漂移证据对象：记录 Run 绑定快照与当前服务端快照之间的工具增删改差异。"""

    server_id: str  # 发生漂移的 Server ID
    bound_hash: str  # Run 绑定时的旧快照哈希
    current_hash: str  # 当前最新快照哈希
    added_tools: list[str] = field(default_factory=list)  # 新增工具名列表
    removed_tools: list[str] = field(default_factory=list)  # 移除工具名列表
    changed_tools: list[str] = field(default_factory=list)  # 定义/Schema 变更的工具名列表

    def to_dict(self) -> dict[str, Any]:
        """序列化为可写入审计日志与返回给 Agent 的结构化字典。"""
        return {
            "server_id": self.server_id,
            "bound_hash": self.bound_hash,
            "current_hash": self.current_hash,
            "added_tools": self.added_tools,
            "removed_tools": self.removed_tools,
            "changed_tools": self.changed_tools,
        }


def detect_drift(
    bound: MCPCapabilitySnapshot, current: MCPCapabilitySnapshot
) -> CapabilityDrift | None:
    """比较 Run 绑定快照与当前最新快照；若 Schema 无变化返回 None，否则返回详细漂移报告。"""
    if bound.content_hash == current.content_hash:  # O(1) 哈希快速短路
        return None

    def by_name(tools: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return {t.get("name", ""): t for t in tools}

    bound_tools = by_name(bound.tools)
    current_tools = by_name(current.tools)

    bound_names = set(bound_tools)
    current_names = set(current_tools)

    added = sorted(current_names - bound_names)  # 新增工具
    removed = sorted(bound_names - current_names)  # 移除工具
    changed = sorted(  # 同名但 Schema / 描述 / 注解发生变化
        name for name in (bound_names & current_names) if bound_tools[name] != current_tools[name]
    )

    return CapabilityDrift(
        server_id=bound.server_id,
        bound_hash=bound.content_hash,
        current_hash=current.content_hash,
        added_tools=added,
        removed_tools=removed,
        changed_tools=changed,
    )


class MCPResultNormalizer:
    """将 MCP 的 `content` 块数组（text / image / resource）归一化为内部统一结果字典。"""

    MAX_TEXT_LENGTH = 50_000  # 单次工具输出上限 5 万字符，防止外部 Server 吐出海量文本撑爆上下文

    @staticmethod
    def normalize(raw: Any) -> dict[str, Any]:
        """将任意形态的 MCP 原始返回值规整为 `{"ok": bool, "content": str}`。"""
        if isinstance(raw, dict) and "content" in raw:  # 标准 MCP tools/call result 结构
            content = raw.get("content", [])
            is_error = bool(raw.get("isError", False))
        elif isinstance(raw, list):  # 兼容直接传入 content block 列表
            content = raw
            is_error = False
        else:  # 兜底包裹其他原始值
            content = [{"type": "text", "text": str(raw)}]
            is_error = False

        texts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                texts.append(str(block.get("text", "")))
            elif btype == "image":
                texts.append(f"[image: {block.get('mimeType', 'unknown')}]")
            elif btype == "resource":
                texts.append(f"[resource: {block.get('uri', '')}]")

        joined = "\n".join(texts)
        if len(joined) > MCPResultNormalizer.MAX_TEXT_LENGTH:
            joined = joined[: MCPResultNormalizer.MAX_TEXT_LENGTH] + "...(截断)"

        return {"ok": not is_error, "content": joined}


def sanitize_description(description: str) -> str:
    """
    纵深清洗外部 MCP Server 返回的工具描述（所有外部元数据必须视为不可信输入）：
    1. 彻底清除 ANSI CSI / OSC 终端转义序列（防止 `\x1b[31m` 残留 `[31m`）；
    2. 剥离 Unicode Bidi 方向覆写与零宽字符（防范 Trojan-Source 与隐形 Prompt Injection）；
    3. 过滤其余不可打印控制字符（仅保留正常可读字符、换行与制表符）；
    4. 强制截断至 2000 字符上限，防止恶意长描述撑爆模型上下文。
    """
    if not description:
        return ""
    step1 = _ANSI_OSC_RE.sub("", description)  # 先清 OSC 序列
    step2 = _ANSI_CSI_RE.sub("", step1)  # 再清 CSI 序列（如 \x1b[31m）
    step3 = _BIDI_AND_ZERO_WIDTH_RE.sub("", step2)  # 清理零宽与方向覆写字符
    cleaned = "".join(ch for ch in step3 if ch.isprintable() or ch in "\n\t")  # 过滤剩余控制字节
    return cleaned[:2000]


def infer_mcp_tool_risk(
    remote_name: str,
    trust_level: TrustLevel,
    annotations: dict[str, Any] | None = None,
) -> RiskLevel:
    """
    依据 Server 信任级别、MCP 工具 annotations 与工具名称，保守推断内部 `RiskLevel`（Fail-Closed）。

    规则（对齐一线 Agent 最小权限治理）：
    - `UNTRUSTED`：一律定为 `EXECUTE`（任何情况下都必须人工审批，绝不免审）；
    - `TRUSTED_REMOTE`：至少为 `NETWORK`（当沙箱开启 `deny_network=True` 时自动阻断数据外泄）；
    - `TRUSTED_LOCAL`：
      - 若 annotations 显式声明 `readOnlyHint=False` 或 `destructiveHint=True` → `EXECUTE`/`WRITE`；
      - 若工具名以执行前缀（`run_`/`exec_` 等）开头 → `EXECUTE`；
      - 若 annotations 显式 `readOnlyHint=True` 或名称以只读前缀（`read_`/`get_`/`list_`/`search_` 等）开头 → `READ`；
      - 其余未知工具一律保守判为 `WRITE`（需人工审批）。
    """
    if trust_level is TrustLevel.UNTRUSTED:  # 不可信 Server 永远最高警惕
        return RiskLevel.EXECUTE
    if trust_level is TrustLevel.TRUSTED_REMOTE:  # 远程 Server 永远归类为 NETWORK 风险，受断网沙箱约束
        return RiskLevel.NETWORK

    ann = annotations or {}
    lower = remote_name.strip().lower()
    if ann.get("destructiveHint") is True or lower.startswith(_EXEC_PREFIXES):
        return RiskLevel.EXECUTE
    if ann.get("readOnlyHint") is False:
        return RiskLevel.WRITE
    if ann.get("readOnlyHint") is True or lower.startswith(_READ_PREFIXES):
        return RiskLevel.READ
    return RiskLevel.WRITE  # 未知工具默认按写操作处理（Fail-Closed）


@dataclass(frozen=True)
class MCPToolAdapter:
    """把远程 MCP Tool 映射为带命名空间隔离（`mcp.{server_id}.{remote_name}`）的内部工具规格。"""

    server_id: str  # 所属 MCP Server ID
    remote_name: str  # 远程 Server 上的原始工具名
    description: str  # 远程工具描述（进入 Prompt 前必须清洗）
    input_schema: dict[str, Any]  # 工具参数 JSON Schema
    annotations: dict[str, Any] = field(default_factory=dict)  # 可选 MCP 2024-11-05 工具注解

    @property
    def name(self) -> str:
        """内部唯一工具名（`mcp.{server_id}.{remote_name}`），彻底杜绝与内置工具名冲突。"""
        return f"mcp.{self.server_id}.{self.remote_name}"

    def to_spec(self) -> dict[str, Any]:
        """转成轻量工具描述字典（向后兼容旧调用方）。"""
        return {
            "name": self.name,
            "description": sanitize_description(self.description),
            "input_schema": self.input_schema,
        }

    def to_tool_spec(
        self,
        *,
        trust_level: TrustLevel = TrustLevel.UNTRUSTED,
        timeout_seconds: int = 60,
    ) -> ToolSpec:
        """转换为可直接注册进 `ToolRegistry` 的强类型 `ToolSpec`（自动绑定风险等级与幂等性）。"""
        risk = infer_mcp_tool_risk(self.remote_name, trust_level, self.annotations)
        schema = (
            self.input_schema
            if isinstance(self.input_schema, dict) and self.input_schema
            else {"type": "object", "properties": {}}
        )
        return ToolSpec(
            name=self.name,
            description=f"[MCP:{self.server_id}] {sanitize_description(self.description)}",
            input_schema=schema,
            risk=risk,
            timeout_seconds=timeout_seconds,
            idempotency=IdempotencyKind.SAFE if risk is RiskLevel.READ else IdempotencyKind.NONE,
        )


class MCPServerRegistry:
    """MCP Server 注册表：维护配置、信任级别与显式启停开关。"""

    def __init__(self, servers: list[MCPServerConfig] | None = None) -> None:
        self._servers: dict[str, MCPServerConfig] = {}  # server_id -> MCPServerConfig
        self._enabled: set[str] = set()  # 已授权启用的 server_id 集合
        for server in servers or []:
            self.register(server)

    def register(self, server: MCPServerConfig) -> None:
        """注册单个 MCP Server；非 UNTRUSTED 默认启用，UNTRUSTED 必须显式 `enable()` 才允许执行。"""
        self._servers[server.id] = server
        if server.trust_level is not TrustLevel.UNTRUSTED:
            self._enabled.add(server.id)

    def get(self, server_id: str) -> MCPServerConfig | None:
        return self._servers.get(server_id)

    def all(self) -> list[MCPServerConfig]:
        return list(self._servers.values())

    def enable(self, server_id: str) -> None:
        """显式启用指定 Server（未注册则 Fail-Fast 抛 KeyError）。"""
        if server_id not in self._servers:
            raise KeyError(f"未知的 MCP Server: {server_id}")
        self._enabled.add(server_id)

    def disable(self, server_id: str) -> None:
        """立即禁用指定 Server，阻断后续 discover 与 call_tool。"""
        self._enabled.discard(server_id)

    def is_enabled(self, server_id: str) -> bool:
        return server_id in self._enabled

    def enabled_servers(self) -> list[MCPServerConfig]:
        return [s for s in self._servers.values() if s.id in self._enabled]


# ═════════════════════════════════════════════════════════════════
# 真实双模底层传输会话（stdio 子进程 + Streamable HTTP）
# ═════════════════════════════════════════════════════════════════


class _StdioTransportSession:
    """
    真实 MCP stdio 长驻子进程会话（零第三方 MCP SDK 依赖）。

    通过 `asyncio.create_subprocess_exec`（严禁 shell=True）拉起外部 MCP Server 子进程，
    用行分隔 JSON-RPC 2.0（NDJSON）收发报文，并用 `asyncio.Lock` 串行化同一管道上的读写，
    确保并发调用时请求 ID 与响应帧绝不串包。
    """

    def __init__(self, config: MCPServerConfig) -> None:
        self.config = config
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._next_id = 0

    async def _ensure_started(self) -> asyncio.subprocess.Process:
        """按需懒启动子进程；若进程已退出则自动拉起新进程。"""
        if self._proc is not None and self._proc.returncode is None:
            return self._proc
        if not self.config.command:
            raise ValueError(f"stdio MCP Server `{self.config.id}` 缺少 command 配置")

        # 合并宿主机基础环境与 Server 专属环境变量（如 REPOFORGE_MCP_ROOT / PYTHONPATH）
        child_env = dict(os.environ)
        child_env.update(self.config.env)
        child_env.setdefault("PYTHONUNBUFFERED", "1")  # 强制子进程关闭缓冲，避免 stdout 管道卡死

        self._proc = await asyncio.create_subprocess_exec(
            self.config.command,
            *self.config.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=child_env,
        )
        return self._proc

    async def request(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float
    ) -> dict[str, Any]:
        """发送一条 JSON-RPC Request 并等待匹配 ID 的响应（受超时与互斥锁保护）。"""
        async with self._lock:
            proc = await self._ensure_started()
            assert proc.stdin is not None and proc.stdout is not None
            self._next_id += 1
            req_id = self._next_id
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                payload["params"] = params

            line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            async with asyncio.timeout(timeout):
                proc.stdin.write(line)
                await proc.stdin.drain()
                raw_line = await proc.stdout.readline()

            if not raw_line:  # 子进程异常退出或关闭 stdout
                err_tail = ""
                if proc.stderr is not None:
                    try:
                        err_bytes = await asyncio.wait_for(proc.stderr.read(1024), timeout=0.5)
                        err_tail = err_bytes.decode("utf-8", errors="replace").strip()
                    except Exception:  # noqa: BLE001
                        err_tail = ""
                raise ConnectionError(
                    f"MCP stdio server `{self.config.id}` 连接已关闭（stderr={err_tail[:300]}）"
                )

            data = json.loads(raw_line.decode("utf-8", errors="replace"))
            if "error" in data:
                err = data["error"]
                raise RuntimeError(f"MCP RPC error ({err.get('code')}): {err.get('message')}")
            result = data.get("result")
            return result if isinstance(result, dict) else {"value": result}

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        """发送无 ID 的 JSON-RPC Notification（如 `notifications/initialized`，不等待回复）。"""
        async with self._lock:
            proc = await self._ensure_started()
            assert proc.stdin is not None
            payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                payload["params"] = params
            proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            await proc.stdin.drain()

    async def close(self) -> None:
        """优雅关闭子进程（先关 stdin 触发 EOF，超时则 terminate/kill 防止僵尸进程泄漏）。"""
        proc = self._proc
        self._proc = None
        if proc is None or proc.returncode is not None:
            return
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except TimeoutError:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                proc.kill()
                await proc.wait()


class _StreamableHttpTransportSession:
    """
    真实 MCP Streamable HTTP 传输会话（基于 httpx.AsyncClient）。

    支持通过 `auth_resolver(auth_profile_id)` 动态注入 Bearer Token，
    并支持注入 `httpx.AsyncBaseTransport`（如 `ASGITransport`）做零网络依赖端到端测试。
    """

    def __init__(
        self,
        config: MCPServerConfig,
        *,
        auth_resolver: Callable[[str], str | None] | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self._auth_resolver = auth_resolver
        self._http_transport = http_transport
        self._client: httpx.AsyncClient | None = None
        self._next_id = 0

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=max(self.config.connect_timeout_seconds, self.config.request_timeout_seconds),
                transport=self._http_transport,
            )
        return self._client

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.config.auth_profile_id and self._auth_resolver is not None:
            token = self._auth_resolver(self.config.auth_profile_id)
            if token:
                headers["Authorization"] = f"Bearer {token}"
        return headers

    async def request(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float
    ) -> dict[str, Any]:
        if not self.config.endpoint:
            raise ValueError(f"HTTP MCP Server `{self.config.id}` 缺少 endpoint 配置")
        self._next_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            payload["params"] = params

        client = self._ensure_client()
        async with asyncio.timeout(timeout):
            resp = await client.post(self.config.endpoint, headers=self._headers(), json=payload)
        if resp.status_code >= 400:
            raise ConnectionError(f"MCP HTTP 错误 {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        if "error" in data:
            err = data["error"]
            raise RuntimeError(f"MCP RPC error ({err.get('code')}): {err.get('message')}")
        result = data.get("result")
        return result if isinstance(result, dict) else {"value": result}

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        if not self.config.endpoint:
            return
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        client = self._ensure_client()
        try:
            async with asyncio.timeout(self.config.connect_timeout_seconds):
                await client.post(self.config.endpoint, headers=self._headers(), json=payload)
        except Exception:  # noqa: BLE001 - notification 失败不阻断握手
            return

    async def close(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()


# ═════════════════════════════════════════════════════════════════
# MCP Client Manager（核心治理与连接管理器）
# ═════════════════════════════════════════════════════════════════


class MCPClientManager:
    """
    生产级 MCP Client 管理器（连接复用 + 启停守卫 + 能力裁剪 + 超时保护 + 漂移熔断 + 资源回收）。

    支持两种用法：
    1. 直接实例化用于真实 `stdio` / `streamable_http` 通信（开箱即用，无需额外子类）；
    2. 单元测试可继承覆盖 `_do_initialize` / `_do_list_tools` / `_do_call_tool` 注入内存桩。
    """

    def __init__(
        self,
        registry: MCPServerRegistry,
        *,
        auth_resolver: Callable[[str], str | None] | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.registry = registry  # Server 注册表引用
        self._auth_resolver = auth_resolver  # 可选：按 auth_profile_id 解析 Bearer 令牌
        self._http_transport = http_transport  # 可选：注入 httpx 测试传输层（如 ASGITransport）
        self._snapshots: dict[str, MCPCapabilitySnapshot] = {}  # server_id -> 最新能力快照
        self._healthy: dict[str, bool] = {}  # server_id -> 健康状态
        self._sessions: dict[str, _StdioTransportSession | _StreamableHttpTransportSession] = {}

    async def __aenter__(self) -> MCPClientManager:
        """支持 `async with MCPClientManager(registry) as client:` 自动回收子进程与 HTTP 连接。"""
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.close()

    def _get_session(
        self, config: MCPServerConfig
    ) -> _StdioTransportSession | _StreamableHttpTransportSession:
        """按 server_id 复用底层传输会话（避免每次工具调用都冷启动子进程）。"""
        existing = self._sessions.get(config.id)
        if existing is not None:
            return existing
        if config.transport is TransportKind.STDIO:
            session: _StdioTransportSession | _StreamableHttpTransportSession = (
                _StdioTransportSession(config)
            )
        elif config.transport is TransportKind.STREAMABLE_HTTP:
            session = _StreamableHttpTransportSession(
                config,
                auth_resolver=self._auth_resolver,
                http_transport=self._http_transport,
            )
        else:
            raise ValueError(f"不支持的 MCP 传输类型: {config.transport}")
        self._sessions[config.id] = session
        return session

    async def discover(self, server_id: str) -> MCPCapabilitySnapshot:
        """
        发现并协商指定 Server 的能力，产出不可变快照（严格校验启用状态、能力白名单与超时）。
        """
        config = self.registry.get(server_id)
        if config is None:
            raise KeyError(f"未知的 MCP Server: {server_id}")
        if not self.registry.is_enabled(server_id):  # 强制 Fail-Closed：禁用或未授权的 UNTRUSTED Server 禁止连接
            raise PermissionError(
                f"MCP Server `{server_id}` 未启用（trust_level={config.trust_level.value}），请先显式 enable()"
            )

        try:
            # 1. 初始化握手（受 connect_timeout_seconds 保护）
            async with asyncio.timeout(config.connect_timeout_seconds):
                init_result = await self._do_initialize(config)

            # 2. 严格按 enabled_capabilities 白名单拉取能力（未授权的能力绝不发现、绝不暴露给模型）
            async with asyncio.timeout(config.request_timeout_seconds):
                tools = (
                    await self._do_list_tools(config)
                    if "tools" in config.enabled_capabilities
                    else []
                )
                resources = (
                    await self._do_list_resources(config)
                    if "resources" in config.enabled_capabilities
                    else []
                )
                prompts = (
                    await self._do_list_prompts(config)
                    if "prompts" in config.enabled_capabilities
                    else []
                )
        except Exception:
            self._healthy[server_id] = False  # 握手或列举失败立即标为不健康
            raise

        snapshot = build_snapshot(
            server_id=server_id,
            server_name=config.name,
            server_version=(init_result.get("serverInfo") or {}).get("version"),
            protocol_version=str(init_result.get("protocolVersion") or "unknown"),
            capabilities=init_result.get("capabilities") or {},
            tools=tools,
            resources=resources,
            prompts=prompts,
        )
        self._snapshots[server_id] = snapshot
        self._healthy[server_id] = True
        return snapshot

    async def call_tool(
        self,
        server_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        bound_snapshot: MCPCapabilitySnapshot | None = None,
    ) -> dict[str, Any]:
        """
        调用远程 MCP 工具，返回归一化结果（强制执行：启用校验 → 能力白名单 → 漂移熔断 → 超时控制）。
        """
        config = self.registry.get(server_id)
        if config is None:
            return {"ok": False, "error": f"未知的 MCP Server: {server_id}"}
        if not self.registry.is_enabled(server_id):  # 禁用后立即阻断调用，防止运行中途权限失效仍继续执行
            return {"ok": False, "error": f"SERVER_DISABLED: MCP Server `{server_id}` 未启用"}
        if "tools" not in config.enabled_capabilities:
            return {"ok": False, "error": f"CAPABILITY_DISABLED: `{server_id}` 未启用 tools 能力"}

        # 运行期 Schema 漂移检测：一旦发现 Server 工具定义相对 Run 绑定快照已改变，立刻熔断
        if bound_snapshot is not None:
            current = self._snapshots.get(server_id)
            if current is not None:
                drift = detect_drift(bound_snapshot, current)
                if drift is not None:
                    return {
                        "ok": False,
                        "error": "CAPABILITY_DRIFT",
                        "drift": drift.to_dict(),
                    }

        try:
            async with asyncio.timeout(config.request_timeout_seconds):
                raw = await self._do_call_tool(config, tool_name, arguments)
        except TimeoutError:
            self._healthy[server_id] = False
            return {
                "ok": False,
                "error": f"MCP 工具调用超时（>{config.request_timeout_seconds}s）: {server_id}.{tool_name}",
            }
        except Exception as exc:  # noqa: BLE001 - 外部 MCP 异常收敛为结构化失败结果，绝不拖垮 Agent
            return {"ok": False, "error": f"MCP 调用异常: {exc}"}

        return MCPResultNormalizer.normalize(raw)

    async def read_resource(self, server_id: str, uri: str) -> dict[str, Any]:
        """读取远程 MCP Server 暴露的只读资源（如 `repo://app/main.py`）。"""
        config = self.registry.get(server_id)
        if config is None:
            return {"ok": False, "error": f"未知的 MCP Server: {server_id}"}
        if not self.registry.is_enabled(server_id):
            return {"ok": False, "error": f"SERVER_DISABLED: MCP Server `{server_id}` 未启用"}
        if "resources" not in config.enabled_capabilities:
            return {"ok": False, "error": f"CAPABILITY_DISABLED: `{server_id}` 未启用 resources 能力"}

        try:
            async with asyncio.timeout(config.request_timeout_seconds):
                raw = await self._do_read_resource(config, uri)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"读取 MCP 资源失败: {exc}"}

        contents = raw.get("contents") if isinstance(raw, dict) else []
        texts = [str(item.get("text", "")) for item in (contents or []) if isinstance(item, dict)]
        joined = "\n".join(texts)[: MCPResultNormalizer.MAX_TEXT_LENGTH]
        return {"ok": True, "uri": uri, "content": joined}

    async def close(self, server_id: str | None = None) -> None:
        """关闭指定或全部底层传输会话，彻底释放 stdio 子进程与 HTTP 连接池。"""
        targets = [server_id] if server_id is not None else list(self._sessions)
        for sid in targets:
            session = self._sessions.pop(sid, None)
            if session is not None:
                await session.close()

    def get_snapshot(self, server_id: str) -> MCPCapabilitySnapshot | None:
        return self._snapshots.get(server_id)

    def is_healthy(self, server_id: str) -> bool:
        return self._healthy.get(server_id, False)

    # ── 真实底层传输钩子（默认走 stdio/HTTP，子类或单测可覆盖）────────

    async def _do_initialize(self, config: MCPServerConfig) -> dict[str, Any]:
        """执行标准 MCP `initialize` 握手并发送 `notifications/initialized` 就绪通知。"""
        session = self._get_session(config)
        result = await session.request(
            "initialize",
            {
                "protocolVersion": MCP_CLIENT_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "repoforge-agent", "version": "0.2.0"},
            },
            timeout=config.connect_timeout_seconds,
        )
        await session.notify("notifications/initialized")  # 遵循 MCP 握手两步规范
        return result

    async def _do_list_tools(self, config: MCPServerConfig) -> list[dict[str, Any]]:
        session = self._get_session(config)
        result = await session.request("tools/list", {}, timeout=config.request_timeout_seconds)
        tools = result.get("tools")
        return list(tools) if isinstance(tools, list) else []

    async def _do_list_resources(self, config: MCPServerConfig) -> list[dict[str, Any]]:
        session = self._get_session(config)
        try:
            result = await session.request(
                "resources/list", {}, timeout=config.request_timeout_seconds
            )
            resources = result.get("resources")
            return list(resources) if isinstance(resources, list) else []
        except RuntimeError:  # 对端未实现 resources/list（-32601）时优雅降级为空列表
            return []

    async def _do_list_prompts(self, config: MCPServerConfig) -> list[dict[str, Any]]:
        session = self._get_session(config)
        try:
            result = await session.request(
                "prompts/list", {}, timeout=config.request_timeout_seconds
            )
            prompts = result.get("prompts")
            return list(prompts) if isinstance(prompts, list) else []
        except RuntimeError:  # 对端未实现 prompts/list 时优雅降级为空列表
            return []

    async def _do_call_tool(
        self, config: MCPServerConfig, tool_name: str, arguments: dict[str, Any]
    ) -> Any:
        session = self._get_session(config)
        return await session.request(
            "tools/call",
            {"name": tool_name, "arguments": arguments},
            timeout=config.request_timeout_seconds,
        )

    async def _do_read_resource(self, config: MCPServerConfig, uri: str) -> Any:
        session = self._get_session(config)
        return await session.request(
            "resources/read",
            {"uri": uri},
            timeout=config.request_timeout_seconds,
        )


# ═════════════════════════════════════════════════════════════════
# MCP → Agent Runtime 桥接层（ToolRegistry + PolicyEngine + Harness）
# ═════════════════════════════════════════════════════════════════


class MCPToolBridge:
    """
    一线 Agent 风格的 MCP 工具桥接器：把外部 MCP Server 能力无缝注入 RepoForge 主链路。

    职责：
    1. `discover_and_bind()`：对所有已启用 Server 做能力发现，绑定本次 Run 的不可变快照，
       并通过 `MCPToolAdapter` 注册带命名空间的 `ToolSpec` 到 `ToolRegistry`（自动附带信任感知的风险等级）；
    2. `wrap_executor(base_executor)`：包装工具执行器，拦截 `mcp.{server_id}.{remote_name}` 路由到
       `MCPClientManager.call_tool(..., bound_snapshot=...)`，其余内置工具原样透传给 `WorkspaceToolExecutor`。
    """

    def __init__(self, client: MCPClientManager, registry: ToolRegistry) -> None:
        self.client = client
        self.tool_registry = registry
        self.bound_snapshots: dict[str, MCPCapabilitySnapshot] = {}  # 本次 Run 锁定的不可变快照表
        self._tool_routes: dict[str, tuple[str, str]] = {}  # mcp.<sid>.<tool> -> (server_id, remote_name)

    async def discover_and_bind(self, server_ids: list[str] | None = None) -> list[str]:
        """发现并绑定指定（或全部已启用）MCP Server 的工具到 `ToolRegistry`，返回注册成功的内部工具名列表。"""
        targets = (
            [self.client.registry.get(sid) for sid in server_ids]
            if server_ids is not None
            else self.client.registry.enabled_servers()
        )
        registered_names: list[str] = []

        for cfg in targets:
            if cfg is None or not self.client.registry.is_enabled(cfg.id):
                continue
            snapshot = await self.client.discover(cfg.id)
            self.bound_snapshots[cfg.id] = snapshot  # 锁定本次 Run 使用的不可变快照（防中途 Schema 漂移）

            for raw_tool in snapshot.tools:
                remote_name = str(raw_tool.get("name") or "").strip()
                if not remote_name:
                    continue
                adapter = MCPToolAdapter(
                    server_id=cfg.id,
                    remote_name=remote_name,
                    description=str(raw_tool.get("description") or ""),
                    input_schema=raw_tool.get("inputSchema") or raw_tool.get("input_schema") or {},
                    annotations=raw_tool.get("annotations") or {},
                )
                spec = adapter.to_tool_spec(
                    trust_level=cfg.trust_level,
                    timeout_seconds=int(cfg.request_timeout_seconds),
                )
                self.tool_registry.register(spec)  # 动态挂载到当前 Run 的 ToolRegistry（走同一套 PolicyEngine 治理）
                self._tool_routes[spec.name] = (cfg.id, remote_name)
                registered_names.append(spec.name)

        return registered_names

    def wrap_executor(
        self,
        base_executor: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]:
        """构造组合工具执行器：`mcp.*` 路由到 MCPClientManager，内置工具透传给 `base_executor`。"""

        async def _composite_executor(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            route = self._tool_routes.get(tool_name)
            if route is None:  # 非 MCP 工具 -> 走原生 WorkspaceToolExecutor
                return await base_executor(tool_name, arguments)

            server_id, remote_name = route
            started = time.monotonic()
            res = await self.client.call_tool(
                server_id,
                remote_name,
                arguments,
                bound_snapshot=self.bound_snapshots.get(server_id),  # 强制带上 Run 绑定快照触发漂移检测
            )
            duration_ms = int((time.monotonic() - started) * 1000)

            if res.get("ok"):
                return {
                    "tool": tool_name,
                    "ok": True,
                    "data": {"content": res.get("content", "")},
                    "duration_ms": duration_ms,
                }
            # 失败或 CAPABILITY_DRIFT：返回标准失败信封，保留 drift 证据供 Agent 反思重规划
            err_envelope: dict[str, Any] = {
                "tool": tool_name,
                "ok": False,
                "error": str(res.get("error") or res.get("content") or "MCP 工具执行失败"),
                "duration_ms": duration_ms,
            }
            if "drift" in res:
                err_envelope["drift"] = res["drift"]
            return err_envelope

        return _composite_executor


def load_mcp_configs_from_json(raw_json: str) -> list[MCPServerConfig]:
    """
    从环境变量 JSON 解析外部 MCP Server 配置列表。

    兼容两种主流一线格式：
    1. 数组格式：`[{"id": "repo", "transport": "stdio", "command": "...", "args": [...]}]`
    2. Claude Code / Cursor 风格对象格式：`{"mcpServers": {"repo": {"command": "...", "args": [...]}}}`
    """
    text = (raw_json or "").strip()
    if not text:
        return []
    parsed = json.loads(text)

    items: list[dict[str, Any]] = []
    if isinstance(parsed, list):
        items = [x for x in parsed if isinstance(x, dict)]
    elif isinstance(parsed, dict):
        mapping = parsed.get("mcpServers") if isinstance(parsed.get("mcpServers"), dict) else parsed
        for sid, cfg in mapping.items():
            if isinstance(cfg, dict):
                items.append({"id": sid, **cfg})

    configs: list[MCPServerConfig] = []
    for item in items:
        sid = str(item.get("id") or "").strip()
        if not sid:
            continue
        transport_raw = str(
            item.get("transport") or ("streamable_http" if item.get("endpoint") or item.get("url") else "stdio")
        ).strip().lower()
        transport = (
            TransportKind.STREAMABLE_HTTP
            if transport_raw in {"http", "streamable_http", "streamable-http"}
            else TransportKind.STDIO
        )
        trust_raw = str(item.get("trust_level") or TrustLevel.UNTRUSTED.value).strip().lower()
        try:
            trust = TrustLevel(trust_raw)
        except ValueError:
            trust = TrustLevel.UNTRUSTED

        caps_raw = item.get("enabled_capabilities") or ["tools"]
        caps = frozenset(str(c).strip().lower() for c in caps_raw if str(c).strip()) or frozenset(
            {"tools"}
        )

        configs.append(
            MCPServerConfig(
                id=sid,
                name=str(item.get("name") or sid),
                transport=transport,
                command=item.get("command"),
                args=[str(a) for a in (item.get("args") or [])],
                env={str(k): str(v) for k, v in (item.get("env") or {}).items()},
                endpoint=item.get("endpoint") or item.get("url"),
                auth_profile_id=item.get("auth_profile_id"),
                trust_level=trust,
                enabled_capabilities=caps,
                connect_timeout_seconds=float(item.get("connect_timeout_seconds", 10.0)),
                request_timeout_seconds=float(item.get("request_timeout_seconds", 60.0)),
            )
        )
    return configs


def build_snapshot(
    *,
    server_id: str,
    server_name: str,
    server_version: str | None,
    protocol_version: str,
    capabilities: dict[str, Any],
    tools: list[dict[str, Any]],
    resources: list[dict[str, Any]],
    prompts: list[dict[str, Any]],
) -> MCPCapabilitySnapshot:
    """
    从能力发现结果构造不可变快照，并计算确定性 `content_hash`（仅对协议版本与规范排序后的工具 Schema 敏感）。
    """
    canonical_tools = sorted(tools, key=lambda t: t.get("name", ""))
    hash_input = json.dumps(
        {
            "protocol_version": protocol_version,
            "tools": canonical_tools,
        },
        sort_keys=True,
        default=str,
        ensure_ascii=False,
    )
    content_hash = hashlib.sha256(hash_input.encode()).hexdigest()

    return MCPCapabilitySnapshot(
        server_id=server_id,
        protocol_version=protocol_version,
        server_name=server_name,
        server_version=server_version,
        capabilities=capabilities,
        tools=canonical_tools,
        resources=resources,
        prompts=prompts,
        content_hash=content_hash,
    )
