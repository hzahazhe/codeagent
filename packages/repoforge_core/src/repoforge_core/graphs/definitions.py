"""LangGraph integration: Graph definitions and execution for RepoForge."""
# 文件文档注释：说明本文件负责集成 LangGraph（主流 AI 工作流框架），定义 RepoForge 项目的工作流图纸与执行记录

# 启用现代类型提示特性，允许在类型还没完全定义好之前就提前引用它的名字
from __future__ import annotations

# 导入 dataclass（自动生成初始化方法 __init__ 的装饰器）和 field（用于定制属性的默认值工厂）
from dataclasses import dataclass, field

# 导入字符串枚举类（StrEnum），把固定选项定义为常量，防止手写字符串拼错
from enum import StrEnum

# 导入 Any 类型，表示“可以是任何数据类型”（通常用于存放结构不固定的配置字典）
from typing import Any

# 导入 UUID（通用唯一识别码）类型和 uuid4 生成函数，用来生成全球唯一的乱码 ID
from uuid import UUID, uuid4

# ==========================================
# 第一部分：定义枚举常量（工位类型、状态、箭头类型）
# ==========================================

# 1. 定义“节点（工位）类型”枚举：流程图里的每个方框代表什么角色？
class NodeKind(StrEnum):
    AGENT = "agent"          # AI 智能体工位：由大模型扮演特定角色（如调研员、程序员、测试员）来思考干活
    TOOL = "tool"            # 固定工具工位：执行确定性的代码逻辑或脚本（如搜索代码库、验证格式），不用大模型瞎猜
    CONDITION = "condition"  # 条件判断工位：像十字路口的交警，根据当前结果决定下一步走哪条岔路
    APPROVAL = "approval"    # 人工审批关卡：走到这里流水线会暂停，等待真人在界面上点“同意”或“拒绝”
    PARALLEL = "parallel"    # 并行分叉点：同时把任务派发给多个工位一起干，提高效率
    JOIN = "join"            # 汇聚点：等待前面所有并行干活的工位都完成后，再把结果汇总往下走
    START = "start"          # 起点工位：整条流水线的入口
    END = "end"              # 终点工位：整条流水线的出口
    SUBGRAPH = "subgraph"    # 子流程图：在这个工位里嵌套调用另一张小流水线图纸


# 2. 定义“节点执行状态”枚举：某个具体工位当前干得怎么样了？
class NodeStatus(StrEnum):
    PENDING = "pending"      # 未开始：还没轮到这个工位干活
    READY = "ready"          # 已就绪：前置工作都做完了，随时可以开始执行
    RUNNING = "running"      # 运行中：这个工位正在干活
    SUCCEEDED = "succeeded"  # 已成功：这个工位顺利完成了任务
    FAILED = "failed"        # 已失败：这个工位干活中途报错了
    SKIPPED = "skipped"      # 已跳过：因为走了别的分支路线，这个工位不用干活，直接略过
    WAITING = "waiting"      # 等待中：比如在审批关卡等待人工点同意


# 3. 定义“连线（箭头）类型”枚举：两个工位之间是怎么连接的？
class EdgeKind(StrEnum):
    NORMAL = "normal"            # 普通箭头：A 干完活，无条件直接传给 B
    CONDITIONAL = "conditional"  # 条件箭头：只有满足特定条件时，才走这条路
    LOOP = "loop"                # 循环打回箭头：检查不合格时，顺着这条箭头退回前面的工位重做
    ERROR = "error"              # 错误处理箭头：当工位报错崩溃时，专门走这条应急通道
    APPROVED = "approved"        # 审批通过箭头：人工点击“同意”后走的路线
    REJECTED = "rejected"        # 审批拒绝箭头：人工点击“拒绝”后走的路线


# ==========================================
# 第二部分：定义数据结构（工位、箭头、图纸、打卡记录）
# ==========================================

# 4. 定义“流程图节点（单个工位）”的数据结构
@dataclass
class GraphNode:
    """A node in an AgentGraph."""

    key: str                                              # 工位的唯一内部代号（英文标识，供代码连线使用，如 "coding_agent"）
    label: str                                            # 工位在前端界面上显示给用户看的名字（如 "Coding"）
    kind: NodeKind = NodeKind.AGENT                       # 工位类型：默认是 AI 智能体（AGENT）类型
    agent_role: str | None = None                         # 如果它是 AI 智能体，具体扮演什么角色？（如 "research" 调研、"coding" 写代码），不是智能体则为 None
    config: dict[str, Any] = field(default_factory=dict)  # 该工位的额外配置字典（比如用哪个大模型、温度参数等），默认每次新建一个空字典 {}
    retry_policy: dict[str, Any] = field(default_factory=dict)  # 报错重试策略字典（比如允许自动重试几次、间隔几秒），默认为空字典 {}
    timeout_seconds: int = 300                            # 工位干活的超时时间：默认 300 秒（5 分钟），超时没干完就强制判定失败


# 5. 定义“流程图连线（单个箭头）”的数据结构
@dataclass
class GraphEdge:
    """An edge in an AgentGraph."""

    source: str                           # 箭头起点：从哪个工位出发（填工位的 key）
    target: str                           # 箭头终点：指向哪个工位（填工位的 key）
    kind: EdgeKind = EdgeKind.NORMAL      # 箭头类型：默认是普通直达箭头（NORMAL）
    condition: str | None = None          # 触发条件名称：如果是条件箭头或循环箭头，写明满足什么条件才走这里（如 "revise_plan"）
    max_iterations: int | None = None     # 最大循环次数限制：如果是打回重做的循环箭头（LOOP），最多允许打回几次？（防止 AI 陷入死循环无限重做）


# 6. 定义“完整流程图图纸”的数据结构（把工位和箭头组装成一张图）
@dataclass
class GraphDefinition:
    """Static definition of an AgentGraph."""

    id: UUID = field(default_factory=uuid4)                  # 图纸的全球唯一 ID，每次新建自动生成
    name: str = ""                                           # 图纸名称（如 "software_change_v1"）
    version: str = "1.0.0"                                   # 图纸版本号，默认是 "1.0.0"
    nodes: list[GraphNode] = field(default_factory=list)     # 存放这张图里所有“工位（GraphNode）”的列表，默认为空列表 []
    edges: list[GraphEdge] = field(default_factory=list)     # 存放这张图里所有“箭头（GraphEdge）”的列表，默认为空列表 []
    entry_node: str = ""                                     # 整张图的入口工位代号（第一个开始干活的工位 key）
    terminal_nodes: list[str] = field(default_factory=list)  # 整张图的终点工位代号列表（走到这些工位代表整条流水线跑完）


# 7. 定义“工位执行打卡记录”的数据结构（当某次任务真正跑起来时，记录每个工位的运行详情）
@dataclass
class NodeExecution:
    """Execution record for a single node in a graph run."""

    id: UUID = field(default_factory=uuid4)      # 这条打卡记录自身的唯一 ID
    run_id: UUID = field(default_factory=uuid4)  # 关联的整次运行任务（Run）的 ID，表明这是哪次大任务里的步骤
    node_key: str = ""                           # 记录这是哪个工位打的卡（对应 GraphNode 的 key）
    attempt_no: int = 1                          # 第几次尝试：默认是第 1 次执行；如果被打回重做或报错重试，这个数字会变成 2、3...
    status: NodeStatus = NodeStatus.PENDING      # 该工位当前的状态，默认是“未开始（PENDING）”
    input_ref: str | None = None                 # 输入数据引用地址：记录传给这个工位什么数据（通常存数据库 ID 或文件路径）
    output_ref: str | None = None                # 输出数据引用地址：记录这个工位干完活产出了什么结果
    started_at: str | None = None                # 开始干活的时间戳
    completed_at: str | None = None              # 干完活结束的时间戳
    error_summary: str | None = None             # 如果干活失败了（FAILED），这里记录报错原因摘要


# ==========================================
# 第三部分：拼装两套现成的业务流水线图纸
# ==========================================

# 图纸一：默认的“软件代码修改”流水线（用于让 AI 自动写代码、改 Bug、跑测试）
SOFTWARE_CHANGE_GRAPH = GraphDefinition(
    name="software_change_v1",        # 图纸名字：软件修改流水线第 1 版
    version="1.0.0",                  # 版本号：1.0.0
    entry_node="validate_input",      # 入口工位：先从“验证输入”开始
    terminal_nodes=["finalize"],      # 终点工位：走到“最终收尾（finalize）”结束

    # 下面列出这条流水线上的全部 13 个工位（在原 11 节点基础上新增复杂度路由器与 Fast Path 轻量计划工位）：
    nodes=[
        # 1. 起点工位：检查用户提交的任务需求是否合法
        GraphNode(key="validate_input", label="Validate Input", kind=NodeKind.START),
        # 2. 工具工位：从代码库里四路检索相关代码并加载 L2/L4 记忆
        GraphNode(key="retrieve_context", label="Retrieve Context", kind=NodeKind.TOOL),
        # 2.5 条件路由工位：零 LLM 复杂度路由器，简单明确单文件分流 Fast Path，中大型改动走 Full Path
        GraphNode(key="complexity_router", label="Complexity Router", kind=NodeKind.CONDITION),
        # 2.6 Fast Path 轻量计划工具工位：确定性合成单文件修改计划，跳过 research + plan 两轮 LLM
        GraphNode(key="fast_plan", label="Fast Plan", kind=NodeKind.TOOL),
        # 3. 调研智能体：阅读检索出来的代码，分析问题原因（Full Path）
        GraphNode(
            key="research_agent", label="Research", kind=NodeKind.AGENT, agent_role="research"
        ),
        # 4. 规划智能体：根据调研结果，制定修改代码的详细计划（Full Path）
        GraphNode(key="plan_agent", label="Plan", kind=NodeKind.AGENT, agent_role="planning"),
        # 5. 计划验证工具：确定性检查计划是否合法、目标文件是否存在且无越权敏感路径
        GraphNode(key="plan_verifier", label="Verify Plan", kind=NodeKind.TOOL),
        # 6. 人工审批关卡：暂停下来，把修改计划呈给人类开发者看，等人类点“同意”才敢动工改代码
        GraphNode(key="approval_gate", label="Approval", kind=NodeKind.APPROVAL),
        # 7. 编程智能体：审批通过后动手改代码（单文件直改；多文件计划自动触发 ParallelDAGExecutor 受控并行修改）
        GraphNode(key="coding_agent", label="Coding", kind=NodeKind.AGENT, agent_role="coding"),
        # 8. 测试智能体：运行自动化测试，检查刚才写的代码能不能跑通
        GraphNode(key="test_agent", label="Test", kind=NodeKind.AGENT, agent_role="test"),
        # 9. 代码审查智能体：审查代码质量、密钥泄漏与 Plan Scope Drift 越界改动
        GraphNode(key="review_agent", label="Review", kind=NodeKind.AGENT, agent_role="review"),
        # 10. 最终结果验证工具：做最后一步的四层综合验证
        GraphNode(key="result_verifier", label="Verify Result", kind=NodeKind.TOOL),
        # 11. 终点工位：整理所有产出并沉淀 L4 经验，正式结束流程
        GraphNode(key="finalize", label="Finalize", kind=NodeKind.END),
    ],

    # 下面用箭头把上面 13 个工位连起来（规定双路径分流、流转顺序和打回重做规则）：
    edges=[
        # 第 1 步 -> 第 2 步：验证输入 -> 检索上下文
        GraphEdge(source="validate_input", target="retrieve_context"),
        # 第 2 步 -> 第 2.5 步：检索上下文 -> 复杂度路由器
        GraphEdge(source="retrieve_context", target="complexity_router"),
        # 复杂度路由分支 A（Fast Path）：明确单文件局部改动 -> 确定性快速计划
        GraphEdge(
            source="complexity_router",
            target="fast_plan",
            kind=EdgeKind.CONDITIONAL,
            condition="fast",
        ),
        # 复杂度路由分支 B（Full Path）：中大型/跨模块改动 -> 调研智能体
        GraphEdge(
            source="complexity_router",
            target="research_agent",
            kind=EdgeKind.CONDITIONAL,
            condition="full",
        ),
        # Fast Path 汇合：快速计划 -> 确定性计划验证（保留完整审批与验证闭环）
        GraphEdge(source="fast_plan", target="plan_verifier"),
        # 第 3 步 -> 第 4 步：调研智能体 -> 规划智能体
        GraphEdge(source="research_agent", target="plan_agent"),
        # 第 4 步 -> 第 5 步：规划智能体 -> 计划验证工具
        GraphEdge(source="plan_agent", target="plan_verifier"),
        # 第 5 步 -> 第 6 步（正常情况）：计划验证通过 -> 进入人工审批关卡
        GraphEdge(source="plan_verifier", target="approval_gate", kind=EdgeKind.NORMAL),
        # 第 5 步 -> 第 4 步（打回循环）：如果计划验证不合格（revise_plan），打回给“规划智能体”重写计划，最多允许重写 3 次
        GraphEdge(
            source="plan_verifier",
            target="plan_agent",
            kind=EdgeKind.LOOP,
            condition="revise_plan",
            max_iterations=3,
        ),
        # 第 6 步 -> 第 7 步（审批通过）：人工点击同意（APPROVED） -> 交给编程智能体写代码
        GraphEdge(source="approval_gate", target="coding_agent", kind=EdgeKind.APPROVED),
        # 第 6 步 -> 第 11 步（审批拒绝）：人工点击拒绝（REJECTED） -> 直接跳到终点结束，不写代码了
        GraphEdge(source="approval_gate", target="finalize", kind=EdgeKind.REJECTED),
        # 第 7 步 -> 第 8 步：编程智能体写完代码 -> 交给测试智能体跑测试
        GraphEdge(source="coding_agent", target="test_agent"),
        # 第 8 步 -> 第 9 步（测试通过）：测试智能体 -> 交给审查智能体做代码 Review
        GraphEdge(source="test_agent", target="review_agent"),
        # 第 8 步 -> 第 7 步（打回循环）：如果测试没跑通（test_retry），打回给“编程智能体”修 Bug，最多打回 2 次
        GraphEdge(
            source="test_agent",
            target="coding_agent",
            kind=EdgeKind.LOOP,
            condition="test_retry",
            max_iterations=2,
        ),
        # 第 9 步 -> 第 10 步（审查通过）：审查智能体 -> 交给最终结果验证工具
        GraphEdge(source="review_agent", target="result_verifier"),
        # 第 9 步 -> 第 7 步（打回循环）：如果代码审查不合格（review_retry），同样打回给“编程智能体”改代码，最多打回 2 次
        GraphEdge(
            source="review_agent",
            target="coding_agent",
            kind=EdgeKind.LOOP,
            condition="review_retry",
            max_iterations=2,
        ),
        # 第 10 步 -> 第 11 步（验证通过）：最终验证工具 -> 走向终点收尾（finalize）
        GraphEdge(source="result_verifier", target="finalize"),
        # 第 10 步 -> 第 8 步（打回循环）：如果最终验证发现问题需要修复（repair），打回给“测试智能体”重新走测试流程，最多 2 次
        GraphEdge(
            source="result_verifier",
            target="test_agent",
            kind=EdgeKind.LOOP,
            condition="repair",
            max_iterations=2,
        ),
    ],
)

# 图纸二：“代码问答”流水线（只读模式，不修改任何代码，专门用来回答用户的代码提问）
CODE_QUESTION_GRAPH = GraphDefinition(
    name="code_question_v1",          # 图纸名字：代码问答流水线第 1 版
    version="1.0.0",                  # 版本号：1.0.0
    entry_node="analyze_query",       # 入口工位：从“分析用户问题”开始
    terminal_nodes=["finish"],        # 终点工位：走到“完成（finish）”结束

    # 列出问答流水线上的 7 个工位：
    nodes=[
        # 1. 起点工位：分析用户提的问题到底想查什么
        GraphNode(key="analyze_query", label="Analyze Query", kind=NodeKind.START),
        # 2. 工具工位：去代码库里搜索相关的代码片段
        GraphNode(key="retrieve_code", label="Retrieve Code", kind=NodeKind.TOOL),
        # 3. 条件判断工位：检查刚才搜出来的代码证据够不够回答这个问题？
        GraphNode(key="evidence_check", label="Check Evidence", kind=NodeKind.CONDITION),
        # 4. 工具工位：如果证据不够，扩大搜索范围再搜一次
        GraphNode(key="expand_retrieval", label="Expand Retrieval", kind=NodeKind.TOOL),
        # 5. 调研智能体：根据搜集到的代码证据，撰写回答内容
        GraphNode(
            key="generate_answer",
            label="Generate Answer",
            kind=NodeKind.AGENT,
            agent_role="research",
        ),
        # 6. 工具工位：核对回答里引用的代码文件名和行号是否真实存在（防止大模型胡编乱造）
        GraphNode(key="verify_citations", label="Verify Citations", kind=NodeKind.TOOL),
        # 7. 终点工位：输出最终回答，结束流程
        GraphNode(key="finish", label="Finish", kind=NodeKind.END),
    ],

    # 用箭头把问答流水线的 7 个工位连起来：
    edges=[
        # 第 1 步 -> 第 2 步：分析问题 -> 搜索代码
        GraphEdge(source="analyze_query", target="retrieve_code"),
        # 第 2 步 -> 第 3 步：搜索代码 -> 检查代码证据是否充足
        GraphEdge(source="retrieve_code", target="evidence_check"),
        # 第 3 步 -> 第 5 步（分支 A：证据充足）：当条件为 "sufficient"（充足）时，直接去“生成回答”
        GraphEdge(
            source="evidence_check",
            target="generate_answer",
            kind=EdgeKind.CONDITIONAL,
            condition="sufficient",
        ),
        # 第 3 步 -> 第 4 步（分支 B：证据不足）：当条件为 "insufficient"（不足）时，去“扩大搜索范围”
        GraphEdge(
            source="evidence_check",
            target="expand_retrieval",
            kind=EdgeKind.CONDITIONAL,
            condition="insufficient",
        ),
        # 第 4 步 -> 第 3 步（打回循环）：扩大搜索完之后，回到“检查证据”工位再看一遍够不够，最多允许补充搜索 2 次
        GraphEdge(
            source="expand_retrieval",
            target="evidence_check",
            kind=EdgeKind.LOOP,
            condition="retry",
            max_iterations=2,
        ),
        # 第 5 步 -> 第 6 步：生成回答后 -> 核对代码引用是否真实
        GraphEdge(source="generate_answer", target="verify_citations"),
        # 第 6 步 -> 第 7 步：核对无误 -> 走向终点完成
        GraphEdge(source="verify_citations", target="finish"),
    ],
)
