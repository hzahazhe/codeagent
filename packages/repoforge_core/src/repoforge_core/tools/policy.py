"""
Policy Engine（策略引擎）────────────────────────────────────────
（模块级文档字符串：说明该模块在 Agent 架构中作为“安检门”的定位、
  为什么需要集中式策略管理、四种风险等级定义，以及三种预置策略模式。）
"""

# 启用延迟类型注解求值（PEP 563）：让类型注解在定义时存储为字符串而非立即求值，
# 既能提升模块加载速度，也支持在类内部直接引用自身类型或使用现代联合类型语法。
from __future__ import annotations

# 导入 dataclass 装饰器（用于自动生成 __init__、__repr__、__eq__ 等样板代码）
# 导入 field 函数（用于自定义属性默认值生成逻辑，避免可变默认值共享问题）
from dataclasses import dataclass, field

# 导入 StrEnum（Python 3.11+ 标准库特性）：继承自 str 和 Enum，
# 枚举成员可直接当作普通字符串使用（如序列化到 JSON 或拼接日志），无需手动调用 .value。
from enum import StrEnum

# 导入 Any 类型注解，表示工具调用的传入参数字典里可以包含任意类型的值
from typing import Any


class RiskLevel(StrEnum):
    """工具的风险等级。"""

    READ = "read"          # 只读操作（如读取文件、搜索代码），无副作用
    WRITE = "write"        # 写入操作（如新建/修改文件、打补丁），会改变工作区状态
    EXECUTE = "execute"    # 执行操作（如运行终端命令、执行测试脚本），可能引发系统级副作用
    NETWORK = "network"    # 网络操作（如请求外部 API、抓取网页），存在数据外泄或引入外部载荷风险


class PolicyDecision(StrEnum):
    """策略决策结果。"""

    ALLOW = "allow"                        # 放行：允许工具直接执行
    DENY = "deny"                          # 拒绝：直接拦截，不执行工具
    REQUIRE_APPROVAL = "require_approval"  # 挂起：暂停执行，转交人类审批（Human-in-the-loop）


# frozen=True 使该类的实例变为“不可变对象（Immutable）”：
# 一旦创建，任何试图修改 decision、reason 等属性的操作都会抛出 FrozenInstanceError，
# 确保安全裁决结果在后续传递和审计过程中绝不会被意外篡改。
@dataclass(frozen=True)
class PolicyResult:
    """一次策略评估的结果。"""

    decision: PolicyDecision           # 核心裁决状态（allow / deny / require_approval）
    reason: str                        # 裁决原因说明（用于写入审计日志或反馈给大模型/用户）
    requires_approval: bool = False    # 是否需要人工介入的布尔标记，默认为 False

    # @property 将方法转换为只读属性，调用方可用 result.allowed 代替 result.allowed()
    @property
    def allowed(self) -> bool:
        # 便捷判断属性：当前裁决是否为“直接放行”
        return self.decision == PolicyDecision.ALLOW

    @property
    def denied(self) -> bool:
        # 便捷判断属性：当前裁决是否为“直接拒绝”
        return self.decision == PolicyDecision.DENY


# 全局硬编码的高危工具黑名单。
# 使用 frozenset（不可变集合）而非普通 set 或 list 的原因：
# 1. 安全性：frozenset 无法在运行时通过 .add() 或 .remove() 被恶意修改；
# 2. 性能：底层基于哈希表实现，`in` 查找的时间复杂度为 O(1)。
DESTRUCTIVE_TOOLS: frozenset[str] = frozenset(
    {
        "workspace.delete_file",  # 永久删除单个文件
        "workspace.delete_tree",  # 递归删除整个目录树（类似 rm -rf）
        "git.force_push",         # 强制推送（可能覆盖远程仓库历史）
        "git.reset_hard",         # 强行重置工作区（会丢弃所有未提交的代码改动）
        "credential.change",      # 修改密码、密钥或凭证信息
    }
)


@dataclass
class PolicyEngine:
    """
    策略引擎核心类：根据当前策略配置，评估每一次工具调用是否合法。
    """

    # 允许免审批直接放行的风险等级集合。
    # 使用 field(default_factory=...) 动态生成默认集合，默认仅包含 RiskLevel.READ（只读放行）。
    allow_without_approval: frozenset[RiskLevel] = field(
        default_factory=lambda: frozenset({RiskLevel.READ})
    )
    # 是否直接封禁一切网络访问（True = 直接拒绝；False = 走后续审批流程）
    deny_network: bool = False
    # 针对特定场景追加的自定义工具黑名单，默认为空的不可变集合
    extra_denied_tools: frozenset[str] = field(default_factory=frozenset)

    def evaluate(self, tool_name: str, risk: RiskLevel, arguments: dict[str, Any]) -> PolicyResult:
        """
        评估一次工具调用。
        输入：工具名称 (tool_name)、该工具声明的风险等级 (risk)、模型传入的参数字典 (arguments)
        输出：不可变的策略评估结果 (PolicyResult)

        核心设计逻辑：采用“漏斗式优先级”，先检查最严格的禁止项（黑名单），再检查放行项（白名单），最后兜底。
        """

        # ── 1. 黑名单校验（最高优先级）：拦截绝对不允许调用的高危工具 ──────────
        # 无论是全局黑名单 DESTRUCTIVE_TOOLS 还是当前实例追加的 extra_denied_tools，命中即拒绝。
        if tool_name in DESTRUCTIVE_TOOLS or tool_name in self.extra_denied_tools:
            return PolicyResult(
                decision=PolicyDecision.DENY,
                reason=f"Destructive operation denied by policy: {tool_name}",
            )

        # ── 2. 参数级敏感路径拦截：防止合法工具被用于篡改核心配置或凭证 ──────────
        # 例如：工具本身是合法的 write_file，但模型传入的 path 参数指向了 ".git/config" 或 ".env"
        if self._has_forbidden_target(arguments):
            return PolicyResult(
                decision=PolicyDecision.DENY,
                reason="目标路径命中禁止清单（如 .git/ 或凭证文件）。",
            )

        # ── 3. 网络隔离拦截：在严格沙箱模式下直接切断网络请求 ─────────────────────
        # 如果当前调用属于网络操作，且策略开启了 deny_network，则直接拒绝（不给人工审批机会）
        if risk == RiskLevel.NETWORK and self.deny_network:
            return PolicyResult(
                decision=PolicyDecision.DENY,
                reason="沙箱禁止网络访问。",
            )

        # ── 4. 白名单直接放行：命中已授权的风险等级 ─────────────────────────────
        # 如果工具的风险等级在 allow_without_approval 集合中，直接放行
        if risk in self.allow_without_approval:
            return PolicyResult(
                decision=PolicyDecision.ALLOW,
                reason=f"{risk.value} 级操作在当前策略下已授权。",
            )

        # ── 5. 升级人工审批：未免审的写、执行、网络操作挂起等待人类确认 ──────────
        # 走到这一步说明没有命中黑名单，但也不在免审白名单内，因此转人工审批
        if risk in (RiskLevel.WRITE, RiskLevel.EXECUTE, RiskLevel.NETWORK):
            return PolicyResult(
                decision=PolicyDecision.REQUIRE_APPROVAL,
                reason=f"{risk.value} 级操作需要人工审批。",
                requires_approval=True,  # 显式标记需要人工审批
            )

        # ── 6. 兜底拒绝（Fail-Closed 原则）────────────────────────────────────
        # 防御性编程：如果未来新增了枚举值或传入了非预期的 risk 类型，默认拒绝而非放行
        return PolicyResult(decision=PolicyDecision.DENY, reason="未知风险等级，默认拒绝。")

    # @staticmethod 声明静态方法：该方法不依赖 PolicyEngine 实例状态（不需要 self），
    # 仅作为一个内聚在类命名空间下的纯工具函数。
    @staticmethod
    def _has_forbidden_target(arguments: dict[str, Any]) -> bool:
        """
        启发式快速检查：扫描参数字典中的常见路径字段，看是否包含敏感文件特征。
        """
        # 禁止访问或修改的敏感路径片段元组：
        # .git/config (Git配置，可注入恶意命令)、.git/hooks (Git钩子，可实现代码执行)、
        # /etc/passwd (Linux系统账户文件)、id_rsa (SSH私钥)、.env (环境变量与密钥文件)
        forbidden_fragments = (
            ".git/config",
            ".git/hooks",
            "/etc/passwd",
            "id_rsa",
            ".env",
            ".aws/credentials",
            ".ssh/",
        )

        # ── 1. 检查标量路径类参数（path / target / file / patch_path）──
        def _is_forbidden_path(raw_path: str) -> bool:
            # 路径归一化：统一 Windows 反斜杠并转小写，防止大小写或 `\` 绕过
            lowered = raw_path.replace("\\", "/").strip().lower()
            parts = lowered.split("/")
            return (
                ".." in parts
                or lowered.startswith("~")
                or any(frag in lowered for frag in forbidden_fragments)
            )

        for key in ("path", "target", "file", "patch_path"):
            value = arguments.get(key)
            if not isinstance(value, str):
                continue
            if _is_forbidden_path(value):
                return True

        # ── 2. 检查 unified diff 补丁内容中的目标路径（封堵 workspace.apply_patch 绕过）──
        # 攻击场景：模型构造 `+++ b/.env` 或 `+++ b/.git/hooks/pre-commit` 的补丁调 apply_patch，
        # 因参数键名是 `patch` 而非 `path`，若不解析补丁头就会直接绕过上面的标量检查。
        patch_text = arguments.get("patch")
        if isinstance(patch_text, str) and patch_text:
            for target_path in _extract_patch_paths(patch_text):
                if _is_forbidden_path(target_path):
                    return True

        # 所有相关参数及补丁目标路径均安全，返回 False
        return False


# ═════════════════════════════════════════════════════════════════
# 补丁目标路径解析辅助（供 PolicyEngine 与 apply_patch 纵深防御共用）
# ═════════════════════════════════════════════════════════════════


def _extract_patch_paths(patch_text: str) -> list[str]:
    """
    从 unified diff 文本中提取所有被修改/新增/删除的目标文件路径。

    解析三类标准 diff 头行：
    - `diff --git a/<p1> b/<p2>`
    - `--- a/<p>` / `+++ b/<p>`（自动跳过 `/dev/null`）
    """
    paths: list[str] = []
    for raw_line in patch_text.splitlines():
        line = raw_line.strip()
        if line.startswith("diff --git "):
            tokens = line.split()
            for tok in tokens[2:4]:  # 提取 a/... 和 b/... 两个路径段
                cleaned = tok.strip('"')
                if cleaned.startswith(("a/", "b/")):
                    cleaned = cleaned[2:]
                if cleaned and cleaned != "/dev/null":
                    paths.append(cleaned)
        elif line.startswith(("--- ", "+++ ")):
            target = line[4:].split("\t", 1)[0].strip().strip('"')
            if target == "/dev/null":  # 新建或删除文件时的占位路径，直接忽略
                continue
            if target.startswith(("a/", "b/")):
                target = target[2:]
            if target:
                paths.append(target)
    return paths


# ═════════════════════════════════════════════════════════════════
# 预置策略实例（工厂函数：根据不同业务场景快速生成配置好的策略引擎）
# ═════════════════════════════════════════════════════════════════


def default_policy() -> PolicyEngine:
    """默认策略：最保守的交互模式。只读操作自动放行，写/执行/网络操作全部转人工审批。"""
    # 直接使用 PolicyEngine 的默认参数初始化
    return PolicyEngine()


def readonly_policy() -> PolicyEngine:
    """
    只读策略：用于“代码解释 / 仓库问答”等纯分析场景。
    将常见的写文件和测试执行工具直接加入 extra_denied_tools 黑名单，
    一旦模型尝试调用这些工具，会在第 1 步直接返回 DENY，而不会弹窗打扰用户审批。
    """
    return PolicyEngine(
        allow_without_approval=frozenset({RiskLevel.READ}),  # 仅放行只读操作
        extra_denied_tools=frozenset(                        # 将写/执行类工具加入实例级黑名单直接拒绝
            {
                "workspace.apply_patch",
                "workspace.edit_file",
                "workspace.run_tests",
                "workspace.write_file",
            }
        ),
    )


def sandboxed_after_approval() -> PolicyEngine:
    """
    沙箱编码策略：当人类已经审批通过了 Agent 的修改计划后启用。
    允许 Agent 在隔离工作区内自主读写代码和运行测试，无需每改一行都弹窗；
    但同时强制开启 deny_network=True 断网，防止 Agent 在无人值守执行时将代码或密钥外传。
    """
    return PolicyEngine(
        # 放宽免审白名单：允许读、写、执行直接放行
        allow_without_approval=frozenset({RiskLevel.READ, RiskLevel.WRITE, RiskLevel.EXECUTE}),
        # 严格封禁网络：任何 NETWORK 级别的工具调用在第 3 步直接 DENY
        deny_network=True,
    )
