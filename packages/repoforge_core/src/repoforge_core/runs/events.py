"""
Run events: append-only event store for auditing and SSE replay.

运行事件（RunEvent）领域模型：采用"仅追加（Append-Only）事件日志"设计，
同时支撑三大核心场景（校招面试常考的 Event Sourcing / SSE 断线重连设计）：
1. 实时推送（SSE Streaming）：后端按 seq 顺序推送给前端，实时呈现 Agent 思考、工具调用与流式输出
2. 断线重连与历史回放（Replay）：客户端携带 Last-Event-ID（即 seq），重连时只需查询 `seq > last_seq` 即可无损补发遗漏事件
3. 审计与可观测性（Auditing）：事件一经写入不可修改（frozen=True），完整还原一次 Run 的全链路轨迹
"""

# 延迟求值类型注解：允许静态方法 create 返回类型直接写 RunEvent 而无需加引号
from __future__ import annotations

# dataclass 定义不可变事件值对象；field 提供默认工厂函数
from dataclasses import dataclass, field
# UTC 与 datetime 用于记录精确的全局统一事件产生时间
from datetime import UTC, datetime
# StrEnum 定义事件大类枚举，便于分类过滤与序列化
from enum import StrEnum
# Any 用于描述结构灵活的 JSON 事件载荷字典值
from typing import Any
# UUID 作为事件主键和 Run 关联键；uuid4 生成默认随机标识
from uuid import UUID, uuid4


class EventCategory(StrEnum):
    """事件大类枚举：将细粒度的事件类型按关注点归类，便于前端订阅过滤与日志检索。"""

    LIFECYCLE = "lifecycle"  # Run 整体生命周期（入队、开始、完成、失败、取消）
    NODE = "node"  # Agent 工作流图节点执行事件（如 Planner/Coder/Reviewer 节点）
    STREAM = "stream"  # 模型流式输出相关事件
    TOOL = "tool"  # 工具调用全过程（请求、启动、完成、失败）
    APPROVAL = "approval"  # 人机审批交互事件（请求审批、用户决策）
    ARTIFACT = "artifact"  # 产成品生成事件（如补丁文件、测试报告）
    USAGE = "usage"  # Token 消耗与费用统计更新事件
    WARNING = "warning"  # 非致命告警事件（如上下文截断、重试提示）


# frozen=True 强制不可变性（Immutability）：事件代表"已经发生的事实"，生成后禁止原地修改字段，保证审计真实性
@dataclass(frozen=True)
class RunEvent:
    """
    追加到 Run 事件日志中的不可变事件对象。

    关键设计字段：
    - seq：同一 run_id 内单调递增的序号，是实现有序渲染与 SSE 断点续传的核心锚点
    - visibility：区分面向普通用户的事件与仅用于内部调试的事件
    - schema_version：为未来事件 payload 结构演进预留向后兼容版本号
    """

    # 事件全局唯一 ID
    id: UUID = field(default_factory=uuid4)
    # 所属 Run 的唯一 ID，用于隔离不同任务的事件流
    run_id: UUID = field(default_factory=uuid4)
    # 单次 Run 内的严格递增顺序号（1, 2, 3...），前端可据此去重、保序及实现 Last-Event-ID 断线续传
    seq: int = 0
    # 具体事件类型标识（采用 `领域.动作` 命名规范，如 "tool.started"）
    type: str = ""
    # 事件业务载荷字典（序列化为 JSON 存储），使用 default_factory=dict 避免共享可变默认值
    payload: dict[str, Any] = field(default_factory=dict)
    # 事件可见性级别（如 "user" 对前端可见，"internal" 仅管理员/审计可见）
    visibility: str = "user"
    # 事件 Schema 版本号，便于后续升级 payload 字段时兼容解析历史事件
    schema_version: int = 1
    # 事件发生的 UTC 时间戳（使用 lambda 工厂确保每次创建取当前时刻）
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    # 静态工厂方法：提供语义更清晰的构造入口，自动填充默认 id、schema_version 和 created_at
    @staticmethod
    def create(
        run_id: UUID,
        seq: int,
        event_type: str,
        payload: dict[str, Any],
        visibility: str = "user",
    ) -> RunEvent:
        """构造一条标准 RunEvent 实例。"""
        # 显式传入核心业务字段，其余元数据由 dataclass 默认工厂生成
        return RunEvent(
            run_id=run_id,
            seq=seq,
            type=event_type,
            payload=payload,
            visibility=visibility,
        )


# ── 常用事件类型常量清单（按大类分组，采用 "资源.动词" 点分命名契约）────
# Common event types
# 1. Run 生命周期事件：追踪任务从排队到终态的流转
LIFECYCLE_EVENTS = [
    "run.queued",  # Run 已创建并进入任务队列等待 Worker 领取
    "run.started",  # Worker 已获取租约并开始执行该 Run
    "run.completed",  # Run 成功执行完毕
    "run.failed",  # Run 因不可恢复错误失败终止
    "run.cancelled",  # Run 被用户主动取消或系统中止
]

# 2. 工作流节点事件：追踪状态图中每个 Agent 节点的执行与流式吐字
NODE_EVENTS = [
    "node.started",  # 某工作流节点开始执行
    "node.completed",  # 某工作流节点执行完成
    "node.failed",  # 某工作流节点执行失败
    "node.output.delta",  # 节点产生的增量流式输出片段（类似 SSE token chunk，降低首字延迟）
    "node.output.committed",  # 节点最终完整输出已落库固化（与增量 delta 区分，确保刷新页面后状态一致）
]

# 3. 工具调用事件：追踪 Agent 与外部环境/代码沙箱的交互
TOOL_EVENTS = [
    "tool.requested",  # LLM 发起工具调用意图（尚未通过策略检查或未开始执行）
    "tool.started",  # 工具通过鉴权/审批，正式开始执行
    "tool.completed",  # 工具执行成功并返回结果
    "tool.failed",  # 工具执行报错、超时或被安全拦截
]

# 4. 审批交互事件：追踪 Human-in-the-Loop 暂停与恢复点
APPROVAL_EVENTS = [
    "approval.requested",  # 策略引擎拦截高危操作，向用户弹出审批请求
    "approval.decided",  # 用户已做出批准或拒绝决定
]

# 5. 产成品事件：追踪生成的补丁、报告、文件等交付物
ARTIFACT_EVENTS = [
    "artifact.created",  # 新的产成品已生成并落盘关联到当前 Run
]

# 6. 资源用量事件：追踪 LLM token 与成本消耗，支持前端实时计费展示
USAGE_EVENTS = [
    "usage.updated",  # 当前 Run 的累计输入/输出 token 或费用指标已更新
]

# 7. 运行告警事件：向用户暴露降级或非致命异常信息
WARNING_EVENTS = [
    "run.warning",  # 运行中发生可恢复告警（如模型限流重试、输出截断）
]
