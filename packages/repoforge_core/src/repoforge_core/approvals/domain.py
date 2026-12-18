"""
Approval domain entity and service.

审批（Approval）是 RepoForge 安全模型（Human-in-the-Loop，人在回路）的核心。
当 Agent 尝试执行写操作（WRITE）、执行代码（EXECUTE）或访问网络（NETWORK）等高风险动作时，
Policy Engine 会生成一个 Approval 请求，暂停 Run 直到用户做出明确决定。

关键概念（校招面试高频设计点）：
- action_hash：规范化的操作哈希，任何参数/作用域/上下文变化都会使旧审批失效（防重放、防篡改）
- 最小权限绑定：审批严格绑定到具体的 Run、具体工具（capability）和具体参数组合
- 状态机保护：仅允许从 PENDING 转换到 APPROVED/REJECTED，防止重复审批或状态回退
- 审批超时（expires_at）：引入有效期，避免长期挂起的过时请求在环境变化后被误批
"""

# 延迟求值类型注解（PEP 563）：允许在类型注解中直接使用尚未定义或自身类型的名称，减少循环导入问题
from __future__ import annotations

# dataclass 用于简洁定义纯领域实体；field 用于为可变默认值或动态默认值提供工厂函数
from dataclasses import dataclass, field
# UTC 用于统一时区标准，避免本地时区差异导致过期判断出错；datetime/timedelta 用于记录与计算时间戳
from datetime import UTC, datetime, timedelta
# StrEnum（Python 3.11+）使枚举成员同时也是 str 子类，便于 JSON 序列化、日志打印及数据库持久化
from enum import StrEnum
# sha256 用于生成不可逆的规范化操作摘要（action_hash），保证参数完整性校验
from hashlib import sha256
# UUID 作为全局唯一主键类型；uuid4 生成随机 UUID 作为默认标识
from uuid import UUID, uuid4


class ApprovalStatus(StrEnum):
    """审批状态机枚举：描述一条审批记录在其生命周期内所处的唯一状态。"""

    PENDING = "pending"  # 初始态：等待用户做出批准或拒绝决定
    APPROVED = "approved"  # 终态之一：用户已明确批准，允许 Agent 继续执行
    REJECTED = "rejected"  # 终态之一：用户已明确拒绝，阻止该操作执行
    EXPIRED = "expired"  # 终态之一：超过 expires_at 仍未处理，审批自动失效
    CANCELLED = "cancelled"  # 终态之一：所属 Run 被用户或系统取消，挂起的审批同步作废


class ActionScope(StrEnum):
    """操作的审批授权范围：控制一次批准可覆盖的粒度，平衡安全性与用户体验。"""

    SINGLE_ACTION = "single_action"  # 最严格：仅授权当前这一次具体工具调用
    BATCH = "batch"  # 批量授权：授权针对同一文件组的一批同类操作
    SESSION = "session"  # 会话级授权：在当前 Run 生命周期内对该类操作放行


# 使用 @dataclass 定义富领域模型（Rich Domain Model），同时承载属性与状态流转不变量校验
@dataclass
class Approval:
    """
    审批实体（领域层纯 Python 模型，不依赖 SQLAlchemy 或 Web 框架）。

    设计思考：
        领域实体只关心业务规则（如状态迁移合法性、哈希计算、过期判断），
        与底层 ORM 表结构解耦，便于单元测试和独立演进。

    示例：
        当 Coding Agent 想在隔离工作区写入文件时：
        Approval(
            run_id=run_123,
            action="workspace.apply_patch",
            files=["src/order.py"],
            risk_level="medium",
            scope=ActionScope.SINGLE_ACTION,
        )
    """

    # 审批记录唯一标识；使用 default_factory=uuid4 确保每次实例化都生成新 UUID，而非类定义时固定一个值
    id: UUID = field(default_factory=uuid4)
    # 关联的任务运行（Run）ID，保证审批严格归属于某一次执行上下文
    run_id: UUID = field(default_factory=uuid4)

    # ── 审批内容 ──────────────────────────────────────────────────
    # 待审批的工具/动作名称，如 "workspace.apply_patch"，用于前端展示和策略匹配
    action: str = ""  # 工具名称，如 "workspace.apply_patch"
    # 规范化操作哈希（用于幂等去重、审批复用校验和防参数篡改）
    action_hash: str = ""  # 规范化操作哈希（用于去重和防篡改）
    # 面向人类审核者展示的操作说明，帮助用户快速理解风险
    description: str = ""  # 人类可读的描述

    # ── 影响范围 ──────────────────────────────────────────────────
    # 受影响的文件路径列表；必须用 default_factory=list，防止多个实例共享同一个可变 list 对象（Python 经典坑点）
    files: list[str] = field(default_factory=list)  # 受影响的文件
    # 待执行的外部命令列表，方便审核者检查是否存在危险命令
    commands: list[str] = field(default_factory=list)  # 待执行的命令
    # 风险等级标识（low / medium / high），可用于前端高亮警示或分级审批策略
    risk_level: str = "medium"  # low / medium / high

    # ── 状态与授权范围 ────────────────────────────────────────────
    # 当前审批状态，新建时强制默认处于 PENDING（待决）态
    status: ApprovalStatus = ApprovalStatus.PENDING
    # 当前审批的作用范围，默认采用最小权限原则（SINGLE_ACTION）
    scope: ActionScope = ActionScope.SINGLE_ACTION

    # ── 用户决定信息 ──────────────────────────────────────────────
    # 用户填写的批准或拒绝理由，用于审计留痕或反馈给 Agent 调整方案
    decision_reason: str | None = None  # 批准/拒绝的理由

    # ── 审计元数据与时间戳 ────────────────────────────────────────
    # 发起审批的主体标识（默认是 "agent"，也可能是具体的子 Agent 名称）
    requested_by: str = "agent"  # 谁请求的
    # 做出最终决定的主体标识（审核通过/拒绝后写入用户名或系统标识）
    decided_by: str | None = None  # 谁决定的
    # 审批发起时间（UTC）；使用 lambda 工厂保证在对象创建当下动态获取时间
    requested_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    # 审批决断时间（UTC）；未处理前为 None
    decided_at: datetime | None = None
    # 审批过期截止时间（UTC），默认 1 小时后失效，防止陈旧审批被误操作放行
    expires_at: datetime = field(default_factory=lambda: datetime.now(UTC) + timedelta(hours=1))

    # 静态方法：不依赖实例状态，属于纯函数，便于在创建 Approval 前或校验审批命中时复用
    @staticmethod
    def compute_action_hash(
        actor_id: UUID,
        capability_id: str,
        arguments: dict,
        scope: ActionScope,
        run_id: UUID,
    ) -> str:
        """
        计算规范化的操作哈希。

        设计原因：
        1. 将 actor_id、capability_id、排序后的 arguments、scope、run_id 全部纳入签名，
           任何参数、目标文件、作用域或运行实例的变化都会产生不同哈希；
        2. 防止 TOCTOU（检查时到使用时）篡改或跨 Run 复用旧审批；
        3. 使用 sorted(arguments.items()) 消除字典键插入顺序差异，保证同义参数生成稳定哈希。
        """
        # 用 "|" 分隔各维度字段并排序参数键值对，拼接出确定性的规范化原始字符串
        raw = f"{actor_id}|{capability_id}|{sorted(arguments.items())}|{scope}|{run_id}"
        # UTF-8 编码后计算 SHA-256 十六进制摘要，截取前 16 位（64 bit）兼顾日志可读性与极低碰撞率
        return sha256(raw.encode()).hexdigest()[:16]  # 取前 16 位，兼顾可读性

    def approve(self, decided_by: str = "user", reason: str = "") -> None:
        """批准此审批：将状态从 PENDING 原子迁移至 APPROVED 并记录审计信息。"""
        # 状态机守卫（Invariant Check）：只允许待决状态的审批被批准，防止已拒绝/已过期/已取消的审批复活
        if self.status != ApprovalStatus.PENDING:
            # 抛出 ValueError 明确暴露非法状态迁移（调用层可转换为领域异常或 409 Conflict）
            raise ValueError(f"Cannot approve {self.status} approval")
        # 更新审批状态为已批准
        self.status = ApprovalStatus.APPROVED
        # 记录决策人，满足安全审计要求
        self.decided_by = decided_by
        # 记录决策理由（可为空字符串）
        self.decision_reason = reason
        # 记录精确的 UTC 决策时间
        self.decided_at = datetime.now(UTC)

    def reject(self, decided_by: str = "user", reason: str = "") -> None:
        """拒绝此审批：将状态从 PENDING 迁移至 REJECTED 并记录拒绝原因。"""
        # 状态机守卫：拒绝操作同样只对 PENDING 态合法，保证终态不可逆（幂等性与审计一致性）
        if self.status != ApprovalStatus.PENDING:
            # 非法迁移直接抛错，避免静默覆盖已有决策结果
            raise ValueError(f"Cannot reject {self.status} approval")
        # 更新审批状态为已拒绝
        self.status = ApprovalStatus.REJECTED
        # 记录拒绝人
        self.decided_by = decided_by
        # 记录拒绝理由（Agent 可据此理解为何被拒并重新规划）
        self.decision_reason = reason
        # 记录精确的 UTC 决策时间
        self.decided_at = datetime.now(UTC)

    def is_expired(self) -> bool:
        """检查审批是否已过期：对比当前 UTC 时间是否已严格超过 expires_at。"""
        # 统一在 UTC 时区下比较时间，避免时区 naive/aware 混用报错
        return datetime.now(UTC) > self.expires_at

    # 使用 @property 将无参查询方法暴露为只读属性，调用更直观（如 approval.is_resolved）
    @property
    def is_resolved(self) -> bool:
        """审批是否已解决（不再处于 PENDING 等待状态，包含批准/拒绝/过期/取消）。"""
        # 只要离开 PENDING 态，即代表该审批节点已完成决策或失效，不再阻塞等待
        return self.status != ApprovalStatus.PENDING
