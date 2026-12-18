"""
兼容层：模型协议的"旧名字"映射 ───────────────────────────────

⚠️ 真正的模型定义在 `repoforge_core/agents/model_provider.py`。

这个文件曾经有一份重复实现（含另一套 ModelResponse 字段），
导致同一个概念有两份互相矛盾的真相：
`model_provider.ModelResponse` 用 `usage` 统计 token，
而这里曾用 `input_tokens` / `output_tokens`。
一旦有人按这里写的字段去构造对象，运行期就会 TypeError。

所以现在它只做一件事：把新名字 alias 成旧名字，
保留历史 import 不炸，同时保证全项目只有一处定义。

新代码请直接用 `model_provider`。

【校招/面试学习要点】
1. 单一真相源（Single Source of Truth, SSOT）：
   在大型工程演进中，同一领域模型绝不能在两个模块各自维护一份定义，
   否则极易出现字段漂移（schema drift）和隐蔽的运行时类型错误。
2. 平滑重构与向后兼容（Compatibility Shim / Re-export Facade）：
   重构模块路径或类名时，保留旧模块作为“薄代理层”做重导出与别名映射，
   可以让存量代码与测试零改动继续运行，实现渐进式迁移。
3. `__all__` 的工程意义：
   显式声明对外公开的符号清单，既规范 `from ... import *` 行为，
   也向 ruff/mypy 等静态分析工具表明这些 re-export 是有意暴露的公开接口。
"""

# 启用 PEP 563 延迟类型注解求值（保持全项目模块头部规范一致）
from __future__ import annotations

# 从唯一真相源 `model_provider` 统一导入所有核心模型协议、数据结构与工厂函数，
# 保证通过 `agents.models` 导入得到的对象与 `agents.model_provider` 完全是同一批类/函数（`is` 为 True）。
from repoforge_core.agents.model_provider import (
    ChatModel,  # 对话大模型抽象协议/基类
    EmbeddingModel,  # 向量嵌入模型抽象协议/基类
    FakeChatModel,  # 测试用假对话模型（避免单测依赖真实外部 API 与费用）
    FakeEmbeddingModel,  # 测试用假向量模型（确定性返回，便于离线测试）
    ModelDelta,  # 流式输出（Streaming）时的单个增量片段数据结构
    ModelMessage,  # 标准化的对话消息结构（role / content / tool_calls 等）
    ModelRequest,  # 调用大模型时的统一请求载荷
    ModelResponse,  # 大模型返回的标准响应结构（含 content、tool_calls、usage）
    ToolCall,  # 模型产出的单次工具调用请求结构（id / name / arguments）
    create_embedding_model,  # 嵌入模型工厂函数（按配置实例化对应 Provider）
    create_model,  # 对话模型工厂函数（按配置/策略实例化对应 Provider）
)

# ── 旧名字 → 新实现（向后兼容的类型别名）──────────────────────────
# 历史代码中曾以 `Message` 引用消息对象，现直接指向 `ModelMessage`
Message = ModelMessage
# 历史代码中曾以 `FakeModel` 引用测试假模型，现直接指向 `FakeChatModel`
FakeModel = FakeChatModel

# 显式导出列表：声明本兼容模块对外暴露的全部公共符号（按字母顺序排列，便于维护和静态检查）
__all__ = [
    "ChatModel",  # 对话模型接口
    "EmbeddingModel",  # 向量模型接口
    "FakeChatModel",  # 测试用假对话模型（新名）
    "FakeEmbeddingModel",  # 测试用假向量模型
    "FakeModel",  # 测试用假对话模型（兼容旧别名）
    "Message",  # 对话消息（兼容旧别名）
    "ModelDelta",  # 流式响应增量块
    "ModelMessage",  # 对话消息（新名）
    "ModelRequest",  # 模型请求对象
    "ModelResponse",  # 模型响应对象
    "ToolCall",  # 工具调用结构
    "create_embedding_model",  # 创建向量模型的工厂函数
    "create_model",  # 创建对话模型的工厂函数
]
