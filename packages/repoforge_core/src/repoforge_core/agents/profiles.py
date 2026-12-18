"""
Agent 配置档案（Agent Profile）──────────────────────────────────

每个 Professional Agent 都有一个 YAML/JSON 档案，定义它的:
- 职责范围（purpose）
- 可使用的工具清单（allowed_tools）
- 输出格式（output_schema）
- 循环次数上限（max_iterations）
- 使用的模型策略（model_policy）

Agent Profile 是 Agent 的"说明书"——Harness 读取它来配置执行参数。

使用方式:
    profile = AGENT_PROFILES["research_agent"]
    harness.execute(request, profile)

【校招/面试学习要点】
1. 配置驱动架构（Configuration-Driven Design）：
   不同角色 Agent 共用同一套 Harness 执行引擎，仅通过声明式 `AgentProfile`
   区分职责、工具白名单、模型档位、步数上限与 Loop 策略，实现“引擎与角色解耦”。
2. 不可变值对象（`@dataclass(frozen=True)` + `tuple`）：
   全局共享的 Profile 常量不能在运行期被某个请求修改。仅设 `frozen=True` 还不够，
   集合字段必须用不可变的 `tuple` 代替可变 `list`，防止出现 `profile.allowed_tools.append(...)`
   破坏并发安全。
3. 确定性 UUID（`uuid5` vs `uuid4`）：
   `uuid4()` 每次生成随机值；`uuid5(namespace, name)` 基于 SHA-1 对同一 `key@version`
   永远产出相同的 UUID，适合作为静态配置实体的稳定主键，方便跨进程关联审计与评测数据。
4. 最小权限原则（Principle of Least Privilege）与职责分离（SoD）：
   研究/规划/审查 Agent 只有只读工具；只有 `coding_agent` 有文件写工具；
   `test_agent` 只跑测试不改源码；`review_agent` 独立审查并强制走 `reflect_verify`。
"""

# 启用 PEP 563 延迟注解求值，允许类方法（如 from_dict）直接以类名 `AgentProfile` 作为返回类型注解
from __future__ import annotations

# dataclass 用于声明轻量级配置数据结构
from dataclasses import dataclass
# Any 用于描述外部反序列化字典中值类型不确定的动态字段
from typing import Any
# UUID 表示标准通用唯一识别码；uuid5 用于根据“命名空间 + 名称”确定性派生 UUID
from uuid import UUID, uuid5

# Profile ID 的命名空间（固定常量，保证跨进程、跨机器一致）
# 只要该命名空间常量不变，同一个 `key@version` 在任何环境计算出的 UUID 都严格一致。
_PROFILE_NAMESPACE = UUID("6f5b1a3e-6a1e-4c8f-9f0a-2c4d5e6f7a8b")


# frozen=True 使实例在创建后完全不可变（禁止重新赋值字段，并自动支持 __hash__），
# 非常适合作为全局只读配置对象在多协程/多线程之间安全共享。
@dataclass(frozen=True)
class AgentProfile:
    """
    Agent 配置档案。

    示例 YAML 表示:
        key: research_agent
        version: 1
        purpose: 研究代码库，理解代码结构和逻辑
        model_policy: quality
        prompt_version: research-v1
        allowed_tools:
          - repository.read_file
          - repository.search_code
        max_iterations: 12
        verifier: research_result_verifier
    """

    # Agent 角色唯一业务标识键（如 "research_agent"），在注册表中作为主键使用
    key: str  # 唯一标识，如 "research_agent"
    # Profile 配置版本号；修改提示词、工具集或策略时可递增版本以便灰度发布与评测对比
    version: int = 1
    # 该 Agent 的核心职责说明（通常会注入 System Prompt，约束模型行为边界）
    purpose: str = ""
    # 模型路由策略档位："quality"（高质量推理）| "balanced"（性价比均衡）| "speed"（低延迟快速）
    model_policy: str = "balanced"  # "quality" | "balanced" | "speed"
    # 关联的 Prompt 模板版本号，用于追踪“哪一版提示词产出了哪次结果”
    prompt_version: str = "v1"
    # 允许该 Agent 调用的工具白名单；使用不可变 tuple 防止共享配置被外部篡改
    allowed_tools: tuple[str, ...] = ()
    # 单次任务允许执行的最大循环轮次上限，避免 Agent 陷入死循环或过度探索
    max_iterations: int = 8
    # 期望输出的结构化 Schema 名称或 JSON Schema 字符串，约束最终产物格式
    output_schema: str = "{}"
    # 关联的结果校验器（Result Verifier）名称，用于验证 Agent 输出是否达标
    verifier: str = ""
    # 选择的 AgentLoop 执行策略名（如 react / plan_execute / reflect_verify），见 agents/loop.py（§7.6）
    strategy: str = "react"  # Loop 策略名，见 agents/loop.py（§7.6）

    @property
    def id(self) -> UUID:
        """
        稳定的 UUID（基于 key + version 派生）。

        为什么不用 uuid4()？
        因为 Profile 是"配置"，同一个 key+version 必须永远得到同一个 ID——
        否则每次调用都变，就没法在事件、审批、评测结果里做关联和追溯。
        uuid5 是"命名空间 + 名字 → 确定性 UUID"的算法，正好适用。
        """
        # 使用 `key@version` 拼接，确保同一 Agent 升级版本后拥有区分度清晰的新 ID
        return uuid5(_PROFILE_NAMESPACE, f"{self.key}@{self.version}")

    @classmethod
    def from_dict(cls, key: str, data: dict[str, Any]) -> AgentProfile:
        """从字典创建 Profile（常用于加载 YAML/JSON 配置文件的反序列化工厂方法）。"""
        return cls(
            # 外部传入的唯一键（通常对应配置字典的顶层 key 或文件名）
            key=key,
            # 版本号缺省为 1
            version=data.get("version", 1),
            # 职责描述缺省为空字符串
            purpose=data.get("purpose", ""),
            # 模型档位缺省为 "balanced"
            model_policy=data.get("model_policy", "balanced"),
            # 提示词版本缺省为 "v1"
            prompt_version=data.get("prompt_version", "v1"),
            # YAML/JSON 解析出来的数组通常是 list，这里显式转成不可变 tuple 以匹配字段类型与安全约束
            allowed_tools=tuple(data.get("allowed_tools", [])),
            # 最大迭代步数缺省为 8
            max_iterations=data.get("max_iterations", 8),
            # 输出结构定义缺省为空 JSON 对象字符串 "{}"
            output_schema=data.get("output_schema", "{}"),
            # 校验器名称缺省为空字符串（表示不绑定特定校验器）
            verifier=data.get("verifier", ""),
            # 执行循环策略缺省为经典 "react"
            strategy=data.get("strategy", "react"),
        )


# ── 预定义的 Professional Agent Profiles ────────────────────────

# 1. 研究型 Agent：专注代码库探索与上下文收集，严格只读，采用高质量模型 + 默认 ReAct 开放探索策略
RESEARCH_AGENT = AgentProfile(
    key="research_agent",  # 角色标识
    version=1,  # 初始版本
    purpose="深入研究代码库，理解代码结构、逻辑和数据流，定位关键代码段",  # 职责边界
    model_policy="quality",  # 代码理解依赖强推理能力，选用高质量档位
    prompt_version="research-v1",  # 绑定研究类提示词模板
    allowed_tools=(  # 仅授予只读仓库检索类工具，杜绝误改文件
        "repository.get_structure",  # 查看目录树结构
        "repository.search_files",  # 按文件名模式查找文件
        "repository.search_code",  # 全文/正则搜索代码内容
        "repository.read_file",  # 读取具体文件内容
        "repository.get_symbol",  # 查询函数/类符号定义
    ),
    max_iterations=12,  # 探索类任务通常需要多轮跳转阅读，给予较宽裕的 12 步预算
    output_schema="research_report",  # 输出结构化的研究报告
    verifier="research_result_verifier",  # 绑定研究结果校验器
)

# 2. 规划型 Agent：根据调研结论输出实施方案，只读权限，选用 Plan-and-Execute 策略
PLANNING_AGENT = AgentProfile(
    key="planning_agent",  # 角色标识
    version=1,  # 初始版本
    purpose="根据研究结果制定修改计划，确定需要修改的文件和具体步骤",  # 职责边界
    model_policy="quality",  # 架构拆解与方案设计要求高逻辑严密性，选用高质量档位
    prompt_version="plan-v1",  # 绑定规划类提示词模板
    allowed_tools=(  # 仅允许只读核验相关文件，不允许直接改代码
        "repository.read_file",  # 读取源码核对细节
        "repository.search_files",  # 确认相关文件路径
        "repository.search_code",  # 检索调用关系与影响面
    ),
    max_iterations=8,  # 规划阶段聚焦收敛方案，步数上限设为 8
    output_schema="implementation_plan",  # 输出结构化的实施计划
    verifier="plan_result_verifier",  # 绑定计划合理性校验器
    strategy="plan_execute",  # 显式使用先规划再执行的 Loop 策略
)

# 3. 编码型 Agent：在隔离工作区落地代码改动，唯一拥有写文件/打补丁权限的角色
CODING_AGENT = AgentProfile(
    key="coding_agent",  # 角色标识
    version=1,  # 初始版本
    purpose="根据批准的计划，在隔离工作区实现代码修改",  # 职责边界（强调“批准后”与“隔离工作区”）
    model_policy="balanced",  # 编码按计划执行，选用效果与成本均衡的档位
    prompt_version="coding-v1",  # 绑定编码类提示词模板
    allowed_tools=(  # 兼具代码阅读与工作区写入能力
        "repository.read_file",  # 读取待修改文件
        "repository.search_files",  # 定位关联文件
        "repository.search_code",  # 检查引用与上下文
        "workspace.edit_file",  # 局部编辑文件
        "workspace.write_file",  # 创建或覆写文件
        "workspace.apply_patch",  # 应用统一补丁（diff/patch）
        "workspace.list_changes",  # 查看当前工作区的变更清单
    ),
    max_iterations=15,  # 改多处文件并反复核对变更通常步骤最多，上限给到 15
    output_schema="code_change_report",  # 输出代码变更报告
    verifier="code_result_verifier",  # 绑定代码结果校验器
)

# 4. 测试型 Agent：专门执行测试与故障定位，与编码 Agent 分离（防“既当运动员又改考卷”）
TEST_AGENT = AgentProfile(
    key="test_agent",  # 角色标识
    version=1,  # 初始版本
    purpose="运行测试验证修改的正确性，分析失败原因",  # 职责边界
    model_policy="balanced",  # 日志分析与测试定位选用均衡档位
    prompt_version="test-v1",  # 绑定测试类提示词模板
    allowed_tools=(  # 仅允许运行测试和读源码，不能修改代码掩盖失败
        "workspace.run_tests",  # 在隔离环境运行测试套件
        "repository.read_file",  # 读取源码与测试文件排查报错
    ),
    max_iterations=10,  # 支持多轮定向复测与日志排查，上限设为 10
    output_schema="test_report",  # 输出测试报告
    verifier="test_result_verifier",  # 绑定测试结果校验器
)

# 5. 审查型 Agent：独立代码评审，只读 + 查 diff，强制采用 Reflect-and-Verify 策略确保高正确性
REVIEW_AGENT = AgentProfile(
    key="review_agent",  # 角色标识
    version=1,  # 初始版本
    purpose="审查代码修改，检查正确性、安全性和代码风格",  # 职责边界
    model_policy="quality",  # 发现隐蔽 Bug 与安全漏洞需要最强推理能力，选用高质量档位
    prompt_version="review-v1",  # 绑定代码审查提示词模板
    allowed_tools=(  # 只读权限 + 差异对比工具，确保评审客观且无副作用
        "repository.read_file",  # 阅读修改前后的完整文件上下文
        "repository.search_files",  # 排查相关模块文件
        "repository.search_code",  # 核查全局引用是否遗漏
        "repository.get_diff",  # 获取代码变更 diff 进行逐行审阅
    ),
    max_iterations=8,  # 评审聚焦差异核验，上限设为 8
    output_schema="review_result",  # 输出审查结论报告
    verifier="review_result_verifier",  # 绑定审查结果校验器
    strategy="reflect_verify",  # 显式使用带独立验证环节的 Loop 策略，提升审查可靠性
)

# Agent Profile 注册表——按 key 查找（字典推导式，O(1) 常数时间检索）
AGENT_PROFILES: dict[str, AgentProfile] = {
    p.key: p for p in [RESEARCH_AGENT, PLANNING_AGENT, CODING_AGENT, TEST_AGENT, REVIEW_AGENT]
}

# 兼容别名：早期代码/测试用 ALL_AGENT_PROFILES 这个名字，
# 保留它避免破坏历史 import（新代码请用 AGENT_PROFILES）。
ALL_AGENT_PROFILES = AGENT_PROFILES
