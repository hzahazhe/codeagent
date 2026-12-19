"""
Agent 配置 API 路由 ──────────────────────────────────────────

对应设计文档 §22.1（Agent）。暴露 Agent Profile（角色定义）的查询接口。

MVP 实现：Agent Profile 目前是内置的领域配置（`profiles.AGENT_PROFILES`），
还没有独立数据库表，所以这里只提供只读查询（GET /agents、GET /agents/{key}），
返回角色的职责、工具权限、Loop 策略、输出 schema 等元数据。

设计亮点（校招面试可讲）：
1. 路由层与领域层解耦：路由只负责将领域对象 `AgentProfile` 转换成 API DTO `AgentResponse`，
   不直接暴露内部数据结构，方便后续底层从内存字典迁移到数据库表时保持接口契约不变。
2. 渐进式演进（MVP 优先）：先用代码级配置保证只读接口和前后端联调跑通，
   创建/更新/删除（POST/PATCH/DELETE）留待 Agent Profile 持久化后补充。
"""

# 启用 PEP 563 延迟求值类型注解，提升导入速度并兼容现代类型语法
from __future__ import annotations

# Any 用于表达策略元数据字典中异构的值类型（既有 str 又有 int）
from typing import Any

# APIRouter 用于模块化组织同前缀路由；HTTPException 用于返回标准 HTTP 错误响应（如 404）
from fastapi import APIRouter, HTTPException
# BaseModel 是 Pydantic v2 数据模型基类，负责响应序列化、类型校验与 OpenAPI Schema 自动生成
from pydantic import BaseModel
# AGENT_PROFILES 是内置的 Agent 角色注册表（key -> AgentProfile）；AgentProfile 是领域配置数据结构
from repoforge_core.agents.profiles import AGENT_PROFILES, AgentProfile
# 导入静态图蓝图定义（单一事实源，供前端工作流可视化与架构检查接口直接消费）
from repoforge_core.graphs.definitions import (
    CODE_QUESTION_GRAPH,
    SOFTWARE_CHANGE_GRAPH,
    GraphDefinition,
)

# 创建 Agent 子路由器：统一挂载在 /api/v1/agents 前缀下，并在 Swagger 文档中归类到 agents 分组
router = APIRouter(prefix="/api/v1/agents", tags=["agents"])

# 内置静态图蓝图注册表（按图名索引）
_GRAPH_DEFINITIONS: dict[str, GraphDefinition] = {
    SOFTWARE_CHANGE_GRAPH.name: SOFTWARE_CHANGE_GRAPH,
    CODE_QUESTION_GRAPH.name: CODE_QUESTION_GRAPH,
}


def _graph_to_dict(graph: GraphDefinition) -> dict[str, Any]:
    """将领域层静态 `GraphDefinition` 序列化为前端工作流画布可直接渲染的 JSON 结构。"""
    return {
        "name": graph.name,
        "version": graph.version,
        "entry_node": graph.entry_node,
        "terminal_nodes": list(graph.terminal_nodes),
        "nodes": [
            {
                "key": n.key,
                "label": n.label,
                "kind": n.kind.value,
                "agent_role": n.agent_role,
                "timeout_seconds": n.timeout_seconds,
            }
            for n in graph.nodes
        ],
        "edges": [
            {
                "source": e.source,
                "target": e.target,
                "kind": e.kind.value,
                "condition": e.condition,
                "max_iterations": e.max_iterations,
            }
            for e in graph.edges
        ],
    }


class AgentResponse(BaseModel):
    """Agent Profile 响应 DTO（数据传输对象），定义对外暴露的只读字段契约。"""

    key: str                  # Agent 唯一标识键（如 planner / coder / reviewer）
    version: int              # 角色配置版本号，便于追踪 Prompt 与策略演进
    purpose: str              # 该 Agent 的职责说明（面向人类和前端展示）
    model_policy: str         # 模型路由策略（如强推理模型 / 轻量快速模型）
    prompt_version: str       # 所绑定的系统提示词版本，用于与评测结果关联溯源
    allowed_tools: list[str]  # 工具白名单（最小权限原则：只读角色不给写文件工具）
    max_iterations: int       # Agent Loop 最大迭代步数上限，防止模型陷入死循环烧光 Token
    output_schema: str        # 期望的结构化输出 Schema 名称（约束 LLM 输出格式）
    verifier: str             # 关联的校验器标识（用于验证该 Agent 的输出是否合格）
    strategy: str             # Agent 循环执行策略名（如 ReAct / Plan-and-Execute）


def _to_response(profile: AgentProfile) -> AgentResponse:
    """将领域层 AgentProfile 映射为接口层 AgentResponse DTO（防腐层转换）。"""
    return AgentResponse(
        key=profile.key,                        # 透传角色唯一键
        version=profile.version,                # 透传配置版本
        purpose=profile.purpose,                # 透传职责描述
        model_policy=profile.model_policy,      # 透传模型选择策略
        prompt_version=profile.prompt_version,  # 透传 Prompt 版本
        # 显式转成 list：领域对象中可能是 tuple/frozenset（不可变集合），这里做拷贝与序列化兼容
        allowed_tools=list(profile.allowed_tools),
        max_iterations=profile.max_iterations,  # 透传最大循环次数
        output_schema=profile.output_schema,    # 透传输出 Schema 名称
        verifier=profile.verifier,              # 透传校验器名称
        strategy=profile.strategy,              # 透传 Loop 策略名
    )


# 注册 GET /api/v1/agents；response_model 让 FastAPI 自动校验输出并过滤多余字段
@router.get("", response_model=list[AgentResponse])
async def list_agents() -> list[AgentResponse]:
    """列出所有内置 Agent Profile（§22.1 GET /agents）。"""
    # 遍历内存注册表中的所有 AgentProfile，逐个转换为前端约定的 AgentResponse 列表
    return [_to_response(p) for p in AGENT_PROFILES.values()]


# 注册静态图蓝图查询接口（必须在 `/{agent_key}` 通配路由之前声明，防止 "graphs" 被误匹配为 agent_key）
@router.get("/graphs", response_model=list[dict[str, Any]])
async def list_graph_definitions() -> list[dict[str, Any]]:
    """列出所有内置 AgentGraph 静态拓扑蓝图（供前端可视化渲染，源自 `graphs/definitions.py` 单一事实源）。"""
    return [_graph_to_dict(g) for g in _GRAPH_DEFINITIONS.values()]


@router.get("/graphs/{graph_name}", response_model=dict[str, Any])
async def get_graph_definition(graph_name: str) -> dict[str, Any]:
    """按名称获取单个 AgentGraph 的完整节点与边定义。"""
    graph = _GRAPH_DEFINITIONS.get(graph_name)
    if graph is None:
        raise HTTPException(status_code=404, detail=f"未知工作流图: {graph_name}")
    return _graph_to_dict(graph)


# 注册 GET /api/v1/agents/{agent_key}；路径参数 agent_key 由 FastAPI 自动提取并传入
@router.get("/{agent_key}", response_model=AgentResponse)
async def get_agent(agent_key: str) -> AgentResponse:
    """获取单个 Agent Profile（§22.1 GET /agents/{agent_id}）。"""
    # 使用 dict.get 安全查找，避免触发 KeyError 导致 500 内部错误
    profile = AGENT_PROFILES.get(agent_key)
    # 找不到对应角色时明确返回 HTTP 404 Not Found，符合 RESTful 规范
    if profile is None:
        raise HTTPException(status_code=404, detail=f"未知 Agent: {agent_key}")
    # 转换为标准响应模型返回
    return _to_response(profile)


# 注册 GET /api/v1/agents/{agent_key}/strategy，专门返回与 Loop 策略相关的子资源视图
@router.get("/{agent_key}/strategy", response_model=dict[str, Any])
async def get_agent_strategy(agent_key: str) -> dict[str, Any]:
    """
    获取 Agent 的 Loop 策略元数据（§7.6）。

    返回该角色使用的策略名及迭代上限，供前端策略面板或调试视图展示。
    """
    # 同样先校验目标 Agent 是否存在
    profile = AGENT_PROFILES.get(agent_key)
    # 若不存在则返回 404，防止静默返回空策略误导调用方
    if profile is None:
        raise HTTPException(status_code=404, detail=f"未知 Agent: {agent_key}")
    # 返回精简的策略元数据字典，只暴露调用方关心的策略字段
    return {
        "agent_key": profile.key,                # 角色标识
        "strategy": profile.strategy,            # Loop 执行策略名
        "max_iterations": profile.max_iterations,  # 最大迭代预算
    }
