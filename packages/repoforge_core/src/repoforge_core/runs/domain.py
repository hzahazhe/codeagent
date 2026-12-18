"""Core domain entities: Run state machine and Graph events."""
# 文件文档注释：说明本文件定义核心业务实体——运行状态机（Run state machine）与图事件

# 启用现代类型提示特性，允许在类型尚未完全定义完之前就提前引用它的名字
from __future__ import annotations

# 从 dataclasses 模块导入工具：
# dataclass：装饰器，能自动帮类生成初始化方法（__init__），省去手写大量重复代码
# field：用于定制类属性的默认值生成方式（比如每次新建对象时动态生成新 ID）
from dataclasses import dataclass, field

# 导入字符串枚举类（StrEnum），用于把固定的几个状态名称定义为常量，防止手写字符串拼错
from enum import StrEnum

# 从 typing 类型标注模块导入：
# TYPE_CHECKING：一个布尔常量，只在代码编辑器做静态语法检查时为 True，程序真正运行时为 False
# ClassVar：用来标注某个变量属于“整个类共享的常量”，而不是某个具体对象独有的属性
from typing import TYPE_CHECKING, ClassVar

# 导入 UUID（通用唯一识别码）类型和 uuid4 生成函数，用来生成全球唯一、绝不重复的乱码 ID
from uuid import UUID, uuid4

# 预留的类型检查导入块：当未来需要导入其他文件的类来做类型提示、又怕引起“循环导入报错”时，会把导入语句写在这里（目前为空，用 pass 占位）
if TYPE_CHECKING:
    pass


# 1. 定义任务运行状态枚举（列出一次任务从开始到结束所有合法的状态名称）
class RunStatus(StrEnum):
    QUEUED = "queued"                      # 排队中：任务刚创建，正在等待执行
    RUNNING = "running"                    # 运行中：任务正在执行
    WAITING_APPROVAL = "waiting_approval"  # 等待审批：执行到关键步骤，停下来等人工确认
    PAUSED = "paused"                      # 已暂停：任务被临时挂起
    SUCCEEDED = "succeeded"                # 已成功：任务顺利跑完（终态）
    FAILED = "failed"                      # 已失败：任务中途出错崩溃（终态）
    CANCELLED = "cancelled"                # 已取消：任务被人为终止（终态）


# 2. 定义运行状态机（像保安一样，严格检查状态能不能从 A 变成 B）
class RunStateMachine:
    """Validates Run status transitions."""

    # _transitions 是一个字典，定义了“当前状态 -> 允许变成的下一个状态集合”的合法路线图：
    # ClassVar 表示这张路线图是全类共用的固定规则，不需要每个任务单独存一份
    #ClassVar 是 typing 模块里的一个特殊类型注解，用来明确告诉类型检查器：这个属性是类变量，不是实例变量。
    #配合 dataclass 排除字段：dataclass 默认会把类体中所有带类型注解的字段变成 __init__ 参数，ClassVar 标注的除外
    _transitions: ClassVar[dict[RunStatus, set[RunStatus]]] = {
        # “排队中”只能变成：运行中、已取消
        RunStatus.QUEUED: {RunStatus.RUNNING, RunStatus.CANCELLED},
        # “运行中”可以变成：等待审批、已暂停、已成功、已失败、已取消
        RunStatus.RUNNING: {
            RunStatus.WAITING_APPROVAL,
            RunStatus.PAUSED,
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        },
        # “等待审批”只能变成：重新运行中、已取消
        RunStatus.WAITING_APPROVAL: {RunStatus.RUNNING, RunStatus.CANCELLED},
        # “已暂停”只能变成：重新运行中、已取消
        RunStatus.PAUSED: {RunStatus.RUNNING, RunStatus.CANCELLED},
        # 下面三个是“大结局”状态，后面跟着空集合 set()，表示一旦进入这三种状态，就不能再变成任何其他状态了
        RunStatus.SUCCEEDED: set(),
        RunStatus.FAILED: set(),
        RunStatus.CANCELLED: set(),
    }

    # @classmethod 表示这是一个类方法，不需要创建对象，直接用 RunStateMachine.can_transition(...) 就能调用
    @classmethod
    def can_transition(cls, current: RunStatus, target: RunStatus) -> bool:
        # 检查目标状态（target）是否在当前状态（current）允许跳转的集合里，返回 True（允许）或 False（禁止）
        return target in cls._transitions.get(current, set())

    @classmethod
    def is_terminal(cls, status: RunStatus) -> bool:
        # 判断一个状态是不是“终态”（大结局）：只要是成功、失败或取消中的任意一种，就说明任务彻底结束了
        return status in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}


# 3. 定义“运行记录”数据类（代表某一个具体任务的单次执行实例）
@dataclass
class Run:
    """A single execution of a task."""

    # 运行记录的唯一 ID：每次创建一个新的 Run 对象时，都会自动调用 uuid4() 生成一个全新的唯一 ID
    id: UUID = field(default_factory=uuid4)
    # 关联的任务 ID：可以是 UUID 类型，也可以是 None（暂未关联任务），默认值为 None
    task_id: UUID | None = None
    # 当前运行状态：新创建的运行记录，默认都处于“排队中（QUEUED）”状态
    status: RunStatus = RunStatus.QUEUED
    # 记录当前使用的工作流图版本号，默认为空字符串
    graph_version: str = ""
    # 记录关联的 LangGraph（AI 智能体框架）对话线程 ID，默认为空字符串
    langgraph_thread_id: str = ""

    # 修改当前运行状态的方法：每次改状态都必须走这个方法，不能直接暴力修改 self.status
    def transition_to(self, target: RunStatus) -> None:
        # 先找状态机保安问一下：能不能从当前状态（self.status）变成目标状态（target）？
        if not RunStateMachine.can_transition(self.status, target):
            # 如果路线图不允许（比如想从“已成功”变回“运行中”），直接抛出 ValueError 报错拦截
            raise ValueError(f"Cannot transition from {self.status} to {target}")
        # 检查通过，正式把当前状态更新为目标状态
        self.status = target
