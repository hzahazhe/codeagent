from __future__ import annotations  # 启用延迟类型注解

from dataclasses import dataclass, field  # 导入 dataclass 及用于设置可变默认值的 field
from enum import (
    StrEnum,  # 导入 StrEnum（Python 3.11+），使枚举成员同时也是字符串类型，便于 JSON 序列化
)
from typing import Any  # 导入 Any 类型用于动态字典载荷
from uuid import UUID  # 导入 UUID 类型用于全局唯一标识符


class TaskStatus(StrEnum):  # 定义任务状态枚举，与底层执行引擎（如 LangGraph）节点状态对齐
    CREATED = "created"  # 已创建（初始状态，尚未检查依赖）
    BLOCKED = "blocked"  # 被阻塞（前置依赖任务尚未完成）
    READY = "ready"  # 就绪（前置依赖已全部满足，等待调度分配）
    ASSIGNED = "assigned"  # 已分配（已指派给具体的子 Agent 实例，尚未开始执行）
    RUNNING = "running"  # 运行中（子 Agent 正在执行任务）
    WAITING_APPROVAL = "waiting_approval"  # 等待审批（涉及高危操作或写权限，挂起等待人工/上级确认）
    COMPLETED = "completed"  # 已完成（任务正常结束并产出结果）
    FAILED = "failed"  # 已失败（执行出错或超时）
    CANCELLED = "cancelled"  # 已取消（被上游主动终止）


class MessageType(StrEnum):  # 定义 Agent 之间结构化通信的消息类型枚举
    TASK_ASSIGNED = "task_assigned"  # 任务指派消息（由调度方发给执行方）
    TASK_ACCEPTED = "task_accepted"  # 任务接收确认消息
    PROGRESS = "progress"  # 执行进度汇报消息
    RESULT = "result"  # 最终执行结果交付消息
    QUESTION = "question"  # 执行过程中的疑问或澄清请求
    REVISION_REQUESTED = "revision_requested"  # 退回修改请求（如 Review 不通过后打回）
    APPROVAL_REQUIRED = "approval_required"  # 请求权限或操作审批的消息
    FAILED = "failed"  # 任务失败通知消息
    CANCELLED = "cancelled"  # 任务取消通知消息


@dataclass(frozen=True)  # 不可变数据类：产物引用一旦生成即固定
class ArtifactRef:  # 定义产物引用类（传引用而非传大文本，避免上下文膨胀）
    id: UUID  # 产物的全局唯一 ID
    artifact_type: str  # 产物类型（如 "code_patch"、"research_report"）
    uri: str  # 产物的存储定位符（如文件路径、对象存储 URI）
    content_hash: str  # 产物内容的哈希值，用于校验完整性与防篡改
    created_by_role: str = ""  # 产出该产物的角色名称，用于溯源审计
    access_scope: str = "root_run"  # 访问可见性范围（默认整个根运行周期内可见）
    immutable: bool = False  # 是否锁定为不可变（关键交付物应设为 True 防止后续被覆盖）


@dataclass  # 可变数据类：任务在生命周期中状态、版本和分配对象会发生变化
class AgentTask:  # 定义可委派的子任务实体类
    id: UUID  # 系统内部生成的任务全局唯一 UUID
    client_id: str  # 计划编排时使用的客户端可读 ID（如 "step-1-research"），用于声明依赖关系
    role: str  # 负责执行该任务的目标角色名称
    title: str  # 任务简短标题
    objective: str  # 具体的任务目标与执行指令描述
    dependencies: tuple[str, ...] = ()  # 前置依赖的任务 client_id 元组
    expected_output_schema: str = ""  # 期望该任务输出的数据结构 Schema 名称或定义
    priority: int = 0  # 任务调度优先级（数值越大或越小视调度器约定）
    token_budget: int = 0  # 分配给该子任务的 Token 预算上限
    status: TaskStatus = TaskStatus.CREATED  # 当前任务状态，默认初始化为 CREATED
    assigned_agent_id: UUID | None = None  # 实际承接该任务的 Agent 实例 ID，未分配时为 None
    version: int = 0  # 乐观锁版本号，防止并发状态更新冲突
    input_artifacts: list[ArtifactRef] = field(default_factory=list)  # 作为输入传递给该任务的产物引用列表（使用 field 避免可变默认值共享）

    def is_ready(self, completed: set[str]) -> bool:  # 判断当前任务是否满足执行前置条件的方法
        return all(dep in completed for dep in self.dependencies)  # 检查 dependencies 中的所有前置任务 ID 是否都已存在于已完成集合 completed 中


@dataclass(frozen=True)  # 不可变数据类：消息发出后不可篡改
class AgentMessage:  # 定义 Agent 间传递的结构化消息模型
    id: UUID  # 消息唯一 ID
    task_id: UUID  # 关联的任务 ID
    sender_role: str  # 发送方角色名
    recipient_role: str  # 接收方角色名
    message_type: MessageType  # 消息类型（必须属于 MessageType 枚举）
    payload: dict[str, Any] = field(default_factory=dict)  # 消息具体数据载荷（纯数据，严禁当作系统指令执行）
    artifact_refs: list[ArtifactRef] = field(default_factory=list)  # 随消息附带的产物引用列表
    correlation_id: UUID | None = None  # 关联 ID，用于将请求（如 QUESTION）与响应串联成上下文链路


def allowed_types_for(recipient_role: str) -> set[MessageType]:  # 定义消息协议白名单查询函数，防止恶意提示词注入越权调度
    common: set[MessageType] = {  # 定义所有普通角色默认允许接收的“安全”状态反馈类消息集合
        MessageType.TASK_ACCEPTED,  # 允许接收任务确认
        MessageType.PROGRESS,  # 允许接收进度更新
        MessageType.RESULT,  # 允许接收结果汇报
        MessageType.QUESTION,  # 允许接收提问
        MessageType.APPROVAL_REQUIRED,  # 允许接收审批请求
        MessageType.FAILED,  # 允许接收失败通知
        MessageType.CANCELLED,  # 允许接收取消通知
    }
    if recipient_role == "coordinator":  # 如果接收方是协调者（coordinator）
        return common | {MessageType.TASK_ASSIGNED, MessageType.REVISION_REQUESTED}  # 使用集合并集运算符，额外允许其接收任务指派与修订请求类消息
    return common  # 非协调者角色仅返回基础安全消息集合# """
