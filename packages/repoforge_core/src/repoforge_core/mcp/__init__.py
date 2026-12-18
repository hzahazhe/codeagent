"""
MCP（Model Context Protocol）集成层统一导出入口。

设计意图（包门面模式 Facade Pattern）：
- 外部模块只需从 `repoforge_core.mcp` 导入，不必关心内部子模块拆分；
- `__all__` 明确声明公开契约，涵盖配置、注册表、双模真实客户端、不可变快照、漂移检测、
  工具适配、描述清洗、风险推断与 Agent 运行时桥接器 `MCPToolBridge`。
"""

from repoforge_core.mcp.client import (
    CapabilityDrift,  # 运行期 Schema 漂移差异证据
    MCPCapabilitySnapshot,  # 绑定到单次 Run 的不可变能力快照
    MCPClientManager,  # 真实双模（stdio + Streamable HTTP）MCP 客户端管理器
    MCPResultNormalizer,  # MCP content 块归一化器
    MCPServerConfig,  # 单个外部 MCP Server 配置模型
    MCPServerRegistry,  # MCP Server 注册表与信任启停管理
    MCPToolAdapter,  # 远端 MCP Tool → 内部命名空间工具规格适配器
    MCPToolBridge,  # 将外部 MCP 能力桥接到 ToolRegistry + PolicyEngine + AgentHarness
    TransportKind,  # 传输协议枚举（STDIO / STREAMABLE_HTTP）
    TrustLevel,  # Server 信任级别枚举（UNTRUSTED / TRUSTED_LOCAL / TRUSTED_REMOTE）
    build_snapshot,  # 不可变快照与确定性 content_hash 工厂函数
    detect_drift,  # 绑定快照 vs 当前快照漂移检测纯函数
    infer_mcp_tool_risk,  # 依据信任级别与工具注解保守推断 RiskLevel
    load_mcp_configs_from_json,  # 从环境变量 JSON 解析 MCP Server 配置（兼容 Claude/Cursor 格式）
    sanitize_description,  # 外部工具描述纵深清洗（ANSI + Bidi + 控制字符 + 截断）
)

__all__ = [
    "CapabilityDrift",
    "MCPCapabilitySnapshot",
    "MCPClientManager",
    "MCPResultNormalizer",
    "MCPServerConfig",
    "MCPServerRegistry",
    "MCPToolAdapter",
    "MCPToolBridge",
    "TransportKind",
    "TrustLevel",
    "build_snapshot",
    "detect_drift",
    "infer_mcp_tool_risk",
    "load_mcp_configs_from_json",
    "sanitize_description",
]
