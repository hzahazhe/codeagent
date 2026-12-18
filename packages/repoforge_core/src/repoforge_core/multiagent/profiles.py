"""
多智能体角色定义（Agent Role Spec）────────────────────────────────

对应设计文档 §14.3 / §14.4。角色**由配置定义，而不是硬编码到调度器**。

`RoleSpec` 是一个纯数据类，描述一个可委派的角色：
- role：角色名（coordinator/research/coding/review/...）
- description：职责说明
- allowed_tools：该角色的默认工具权限
- allowed_delegates：该角色可以把任务委派给哪些其它角色（§14.4）
- max_concurrency：并发上限

默认提供五个角色（§14.3 推荐）：
Coordinator / Research / Planning / Coding / Review / Test。

关键约束（§14.4）：Agent 只能把任务委派给 `allowed_delegates` 中的
角色，子 Agent 不能自行扩大委派范围。

【校招/面试学习要点】
1. 为什么在 `agents/profiles.py` 之外，多智能体层还有一份 `RoleSpec`？
   - `agents/profiles.py`（`AgentProfile`）描述单个 Agent 的执行配置（模型档位、Prompt 版本、Loop 策略、Verifier）；
   - 本文件的 `RoleSpec` 描述多智能体协同关系（谁能委派给谁 `allowed_delegates`、角色级并发度 `max_concurrency`、
     写权限快捷标记 `writes_files`），两者关注点分离（Separation of Concerns）。
2. 有向无环的委派拓扑（DAG Delegation）防递归风暴：
   - 只有 `coordinator` 可以向 5 类专业角色派活，且自身不写文件；
   - 仅 `coding` 允许向 `test` 二级委派（改完即测）；
   - `research / planning / test / review` 均不可再委派（`allowed_delegates=()`），从拓扑上杜绝循环委派与 Fork Bomb。
3. 不可变对象 + 工厂函数：
   - `RoleSpec` 用 `@dataclass(frozen=True)` + `tuple` 保证只读安全；
   - `default_role_specs()` 每次构建新字典，避免调用方修改自定义角色表时污染全局 `ROLE_SPECS`。
"""

# 启用 PEP 563 延迟类型注解求值
from __future__ import annotations

# dataclass 用于声明轻量级的只读角色规范数据类
from dataclasses import dataclass


# frozen=True 保证角色配置在运行期完全不可变，防止某个子任务篡改全局角色白名单或委派范围
@dataclass(frozen=True)
class RoleSpec:
    """
    一个可委派的 Agent 角色定义。

    字段：
    - role: 角色唯一名（如 "research"）
    - description: 职责说明（会进入子 Agent 的 system prompt）
    - allowed_tools: 默认工具权限（工具名列表）
    - allowed_delegates: 可委派给哪些角色（角色名集合，空表示不可委派）
    - max_concurrency: 该角色最大并发子任务数
    - writes_files: 是否允许写文件（用于权限校验的快捷判断）
    """

    # 角色唯一标识符（如 "coordinator" / "research" / "coding"），作为注册表和委派图节点名
    role: str
    # 角色职责边界说明，通常会拼入子 Agent 的 System Prompt 引导其行为
    description: str = ""
    # 该角色默认允许使用的工具白名单（最终仍会与上层权限求交集，见 permissions.py）；用 tuple 保证不可变
    allowed_tools: tuple[str, ...] = ()
    # 允许该角色向下委派的目标角色名白名单；空元组 () 表示该角色是叶子执行者，不能再派发子任务
    allowed_delegates: tuple[str, ...] = ()
    # 该角色允许同时并行运行的子任务数量上限，用于控制并发扇出与资源占用
    max_concurrency: int = 1
    # 写文件能力的布尔快捷标记，默认 False（遵循最小权限与默认拒绝原则）
    writes_files: bool = False


# ── 默认角色（§14.3 推荐角色）───────────────────────────────────

# Coordinator：理解目标、拆分任务、汇总结果，**不直接写文件**（§14.3）
# 设计原因：把“指挥编排”与“动手改代码”隔离，Coordinator 只需全局只读视角，避免既当调度器又直接破坏工作区。
COORDINATOR_AGENT = RoleSpec(
    role="coordinator",  # 总控协调者角色名
    description="理解目标、拆分任务、提出预算分配、汇总结果，不直接修改文件。",  # 职责边界
    allowed_tools=("repository.read_file", "repository.search_files"),  # 仅授予基础只读检索工具，用于理解需求与上下文
    allowed_delegates=("research", "planning", "coding", "review", "test"),  # 唯一拥有全专业角色委派权的总控节点
    max_concurrency=1,  # 单个根任务只需一个主 Coordinator，避免多头指挥
    writes_files=False,  # 严禁直接修改文件
)

# Research：代码与资料调研专家，纯只读，支持较高并发度以并行检索多个模块
RESEARCH_AGENT = RoleSpec(
    role="research",  # 研究角色名
    description="搜索文档、代码和外部资料，输出研究报告，只读。",  # 职责边界
    allowed_tools=("repository.read_file", "repository.search_files", "repository.get_symbol"),  # 配备读文件、搜文件、查符号三类只读工具
    allowed_delegates=(),  # 叶子角色，禁止再向下委派
    max_concurrency=3,  # 只读任务无写冲突，允许最多 3 个子调研任务并行扇出提速
    writes_files=False,  # 严格只读
)

# Planning：方案设计专家，只读权限，产出实施步骤、依赖关系与风险评估
PLANNING_AGENT = RoleSpec(
    role="planning",  # 规划角色名
    description="输出实施计划、依赖和风险，只读。",  # 职责边界
    allowed_tools=("repository.read_file", "repository.search_files"),  # 只读代码库核对架构与依赖
    allowed_delegates=(),  # 叶子角色，不向下委派
    max_concurrency=2,  # 允许最多 2 个独立子模块的规划并行进行
    writes_files=False,  # 严格只读
)

# Coding：代码实现专家，唯一具备写权限的角色，并允许将验证工作委派给 Test 角色
CODING_AGENT = RoleSpec(
    role="coding",  # 编码角色名
    description="在批准后修改代码，输出代码变更报告。",  # 职责边界（强调“批准后”才改代码）
    allowed_tools=(  # 读源码 + 精准编辑/写入/打补丁 + 查看变更清单（最终仍与父 Run 权限求交集）
        "repository.read_file",  # 读取待改代码
        "repository.search_files",  # 查找关联文件
        "repository.search_code",  # 检索符号引用
        "workspace.edit_file",  # 精准局部替换（主力改码工具）
        "workspace.write_file",  # 新建或覆写小文件
        "workspace.apply_patch",  # 通过结构化补丁修改工作区文件
        "workspace.list_changes",  # 检查已产生的变更集合
    ),
    allowed_delegates=("test",),  # 允许单向委派给 test 做自测验证（注意不能委派给自己或 coordinator，防止成环）
    max_concurrency=2,  # 适度限制并发编码数，降低多路修改工作区的冲突概率
    writes_files=True,  # 全系统唯一开启写文件权限的执行角色
)

# Test：测试验证专家，在沙箱中运行测试并定位失败原因，禁止修改业务源码
TEST_AGENT = RoleSpec(
    role="test",  # 测试角色名
    description="运行测试验证修改正确性，分析失败原因，强制沙箱。",  # 职责边界（强调强制沙箱隔离执行）
    allowed_tools=("workspace.run_tests", "repository.read_file"),  # 仅允许跑测试和读代码，防止通过改代码掩盖失败
    allowed_delegates=(),  # 叶子角色，不可再委派
    max_concurrency=2,  # 允许最多 2 个测试子任务并行执行（如单元测试与集成测试）
    writes_files=False,  # 不直接修改仓库源码
)

# Review：独立代码审查者，与 Coding 彻底分离（职责分离原则），只读审查 diff 与上下文
REVIEW_AGENT = RoleSpec(
    role="review",  # 审查角色名
    description="独立审查代码改动，检查正确性、安全性和引用，只读。",  # 职责边界
    allowed_tools=("repository.read_file", "repository.get_diff", "repository.search_files"),  # 只读 + 获取代码差异 diff
    allowed_delegates=(),  # 叶子角色，不可再委派
    max_concurrency=1,  # 单一审查视角统一把关，避免多 Reviewer 结论冲突
    writes_files=False,  # 严格只读，只提意见不直接改代码
)


def default_role_specs() -> dict[str, RoleSpec]:
    """返回默认角色注册表（按角色名索引）。"""
    # 将内置的 6 个默认角色组织为列表（每次调用生成新的 dict 副本，便于测试或业务按需扩展而不污染全局常量）
    specs = [
        COORDINATOR_AGENT,
        RESEARCH_AGENT,
        PLANNING_AGENT,
        CODING_AGENT,
        TEST_AGENT,
        REVIEW_AGENT,
    ]
    # 使用字典推导式构造 `role名 -> RoleSpec` 映射，提供 O(1) 按角色名检索
    return {s.role: s for s in specs}


# 默认角色注册表（模块级常量，便于直接引用）
ROLE_SPECS: dict[str, RoleSpec] = default_role_specs()
