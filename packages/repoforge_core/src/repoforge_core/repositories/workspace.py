"""
Git workspace management and sandboxed process execution.

工作区（Workspace）和沙箱（Sandbox）是 RepoForge 安全执行代码修改的基础设施。
对于 Coding Agent 来说，最核心的安全问题是"纵深防御（Defense in Depth）"：
即使 LLM 被 Prompt Injection 诱导或产生幻觉，也不能破坏宿主机或污染用户原仓库。

关键概念（校招面试高频安全架构考点）：
- 隔离工作区：每个写操作的 Run 获得一个独立的 Git worktree，共享 Git 对象库（省磁盘、创建快）但拥有独立工作目录
- Canonical Containment Check（规范化包含检查）：防止 `../../etc/passwd` 或符号链接（symlink）路径逃逸
- 禁止 shell=True：子进程只接受可执行文件 + 参数数组（argv），彻底杜绝 Shell 命令注入（如 `; rm -rf /`）
- 最小权限沙箱：命令白名单 + 环境变量白名单 + 默认断网 + CPU/内存/进程数/输出字节上限

安全边界：
- 不允许修改用户原仓库（原仓库只读参考，所有改动落盘在独立 worktree）
- 不允许符号链接逃逸（resolve() 会彻底展开 symlink 再校验父子关系）
- 环境变量按 allowlist 注入（避免泄露宿主机中的 API Key、数据库密码等机密）
- stdout/stderr 有大小和行数上限（防止死循环日志打爆内存或磁盘）
"""

# 延迟求值类型注解，兼容前向引用并减少运行时注解开销
from __future__ import annotations

# dataclass 用于定义轻量配置与领域对象；field 用于安全声明可变默认容器与动态默认值
from dataclasses import dataclass, field
# StrEnum 提供强类型且可直接序列化的字符串枚举
from enum import StrEnum
# pathlib.Path 提供跨平台路径运算、resolve() 规范化与 relative_to() 包含校验
from pathlib import Path
# UUID 作为工作区、Run、仓库的唯一标识类型；uuid4 生成默认随机标识
from uuid import UUID, uuid4


class WorkspaceStatus(StrEnum):
    """工作区生命周期状态机：从创建、修改、验证到最终归档或销毁。"""

    CREATING = "creating"  # 初始态：已分配工作区元数据，正在初始化目录
    PREPARING = "preparing"  # 准备中：正在执行 `git worktree add` 检出基线代码
    READY = "ready"  # 就绪态：工作区干净可用，允许 Agent 读取和写入文件
    MODIFIED = "modified"  # 已修改态：Agent 已对工作区写入补丁或改动文件
    TESTED = "tested"  # 已验证态：已在沙箱中完成测试/静态检查
    ARCHIVING = "archiving"  # 归档中：正在导出 diff/patch 产成品并准备回收目录
    ARCHIVED = "archived"  # 已归档态：终态之一，工作区保留为只读或仅留存产物
    DISCARDED = "discarded"  # 已丢弃态：终态之一，任务失败或取消后直接清理释放磁盘


class SandboxMode(StrEnum):
    """沙箱隔离级别枚举：按任务风险分层施加不同的权限收敛策略。"""

    TRUSTED_READONLY = "trusted_readonly"  # 最低风险：纯代码问答/分析，禁止一切写文件与副作用操作
    SANDBOXED = "sandboxed"  # 标准隔离：拥有独立可写工作区，但默认断网且受资源配额与命令白名单限制
    EXTERNAL_ACTION = "external_action"  # 高风险模式：涉及外部交互（如 git push、访问外部 API），必须配合强审批


@dataclass
class Workspace:
    """
    隔离工作区领域模型。

    每个需要修改代码的 Run 会创建一个独立的 Git worktree：
    {workspace_root}/{repository_id}/{run_id}/repo

    为什么用 git worktree 而不是整库 git clone？
    - 速度极快：复用原仓库的 .git 对象库，无需重复拷贝历史 commit
    - 强隔离性：每个 Run 拥有独立的 HEAD、暂存区和工作树，互不干扰且绝不污染用户原目录
    """

    # 工作区自身唯一 ID
    id: UUID = field(default_factory=uuid4)
    # 绑定的 Run ID（1:1 隔离，保证并发 Run 之间不会相互覆盖文件）
    run_id: UUID = field(default_factory=uuid4)
    # 关联的源仓库 ID
    repository_id: UUID = field(default_factory=uuid4)
    # 工作区检出所基于的 Git commit SHA，确保修改始终基于确定的代码快照
    base_revision: str = ""  # 基于哪个 commit

    # ── 文件系统路径 ──────────────────────────────────────────────
    # 工作区根目录绝对路径（安全校验的沙箱边界锚点）
    workspace_path: str = ""  # 工作区根目录
    # 工作区内的 Git 仓库目录路径（通常为 workspace_path 下的 repo 子目录）
    repo_path: str = ""  # Git 仓库目录

    # ── 状态与模式 ────────────────────────────────────────────────
    # 当前工作区生命周期状态，默认从 CREATING 起步
    status: WorkspaceStatus = WorkspaceStatus.CREATING
    # 当前沙箱隔离级别，默认采用受限的 SANDBOXED 模式
    sandbox_mode: SandboxMode = SandboxMode.SANDBOXED

    # ── 安全约束（白名单 + 黑名单双重防护）────────────────────────
    # 允许修改的文件路径白名单；为空表示不额外限制（由其他策略和 forbidden_paths 兜底）
    allowed_paths: list[str] = field(default_factory=list)  # 允许修改的文件列表
    # 禁止访问或修改的高危敏感路径通配符黑名单（如环境变量密钥、Git 配置、凭据文件）
    forbidden_paths: list[str] = field(
        default_factory=lambda: [".env", ".git/config", "credentials.*"]
    )

    # ── 生命周期时间 ──────────────────────────────────────────────
    # 工作区创建时间字符串（ISO-8601 格式）
    created_at: str = ""
    # 工作区过期时间；超时后由后台清理任务自动回收，防止磁盘泄漏
    expires_at: str | None = None  # 过期后自动清理

    def resolve_path(self, relative_path: str) -> Path:
        """
        解析并验证工作区内的路径（Canonical Containment Check 经典实现）。

        安全检查步骤：
        1. 对 workspace_path 和拼接后的 target 均调用 resolve()，彻底消除 `..`、`.` 以及符号链接（symlink）
        2. 使用 target.relative_to(workspace_root) 判断规范化后的真实路径是否仍在工作区目录树内
        3. 如果不在（抛 ValueError），立刻转为 PermissionError 拒绝访问，阻断路径穿越攻击（Path Traversal）

        面试加分点：
        为什么不能只用 `str(target).startswith(str(workspace_root))`？
        因为存在前缀混淆漏洞！例如 `/data/ws10/secret` 也以 `/data/ws1` 开头，
        而 `Path.relative_to()` 按路径段（path components）严格比对，不存在前缀绕过漏洞。
        """
        # 将工作区根目录规范化为绝对真实路径（解析掉所有符号链接与相对段）
        workspace_root = Path(self.workspace_path).resolve()
        # 将用户/Agent 传入的相对路径拼接到根目录后再规范化（注意：若 relative_path 是绝对路径，`/` 运算符会直接覆盖左侧，随后仍会被 relative_to 拦截）
        target = (workspace_root / relative_path).resolve()

        # Canonical containment check（规范路径包含性校验）
        try:
            # 若 target 不是 workspace_root 或其子路径，Path.relative_to 会抛出 ValueError
            target.relative_to(workspace_root)
        except ValueError as exc:
            # 保留异常链（from exc），并向上抛出明确的权限拒绝异常
            raise PermissionError(
                f"Path escape detected: {relative_path} resolves outside workspace"
            ) from exc

        # 校验通过，返回可安全用于文件读写的绝对 Path 对象
        return target

    def is_path_allowed(self, relative_path: str) -> bool:
        """检查文件路径是否在 allowed_paths 白名单中。"""
        # 如果未配置白名单（空列表），表示不启用路径白名单收敛，默认放行
        if not self.allowed_paths:
            return True  # 没有限制 = 全部允许
        # 配置了白名单时，仅允许精确命中白名单的文件路径
        return relative_path in self.allowed_paths

    def is_path_forbidden(self, relative_path: str) -> bool:
        """检查文件路径是否命中 forbidden_paths 敏感文件黑名单（支持通配符匹配）。"""
        # 延迟导入标准库 fnmatch（Unix Shell 风格通配符匹配，如 credentials.*）
        import fnmatch

        # 只要命中任意一条禁止模式即返回 True，阻止读写敏感配置或凭据
        return any(fnmatch.fnmatch(relative_path, pattern) for pattern in self.forbidden_paths)


@dataclass
class ProcessConfig:
    """
    安全子进程执行配置。

    核心安全约束（防止 RCE 与资源耗尽 DoS）：
    - 禁止 shell=True（直接 execve 参数数组，防止分号/管道/反引号命令注入）
    - 命令必须在 COMMAND_ALLOWLIST 中
    - 工作目录必须在 workspace 内
    - 环境变量按 allow_env_vars 白名单注入（避免把宿主机 OPENAI_API_KEY 等泄露给不受信任的测试脚本）
    - 超时 + stdout/stderr 字节上限 + CPU/内存/子进程数配额（防 Fork Bomb 与死循环）
    """

    # 待执行的可执行文件名或绝对路径（例如 "pytest"）
    program: str  # 可执行文件路径
    # 命令行参数数组（强制使用 list[str] 而非拼接字符串，杜绝 Shell 解析注入）
    args: list[str] = field(default_factory=list)  # 参数数组（不是字符串！）
    # 子进程启动的工作目录（应为通过 resolve_path 校验后的工作区路径）
    cwd: str = ""  # 工作目录

    # ── 安全约束 ──────────────────────────────────────────────────
    # 单次进程执行最大超时时间（秒），默认 5 分钟，防止死循环测试永久占用 Worker
    timeout_seconds: int = 300  # 超时
    # 标准输出最大采集字节数（10 MB），防止海量日志撑爆内存或数据库
    max_stdout_bytes: int = 10 * 1024 * 1024  # 10 MB
    # 标准错误最大采集字节数（1 MB）
    max_stderr_bytes: int = 1 * 1024 * 1024  # 1 MB
    # 是否允许子进程访问网络；默认关闭（False），防止恶意代码外传源码或下载未知载荷
    allow_network: bool = False  # 是否允许网络
    # 允许透传给子进程的环境变量名白名单（默认空，即最小化干净环境）
    allow_env_vars: list[str] = field(default_factory=list)  # 允许传递的环境变量

    # ── 资源限制（容器/cgroup 模式下生效）─────────────────────────
    # CPU 配额上限（2.0 表示最多使用 2 个逻辑核）
    cpu_limit: float = 2.0  # CPU 核数
    # 内存上限（2048 MB = 2 GB），防止 OOM 拖垮宿主机
    memory_mb: int = 2048  # 内存上限
    # 最大可派生子进程/线程数（50），防御 Fork Bomb 攻击
    max_processes: int = 50  # 最大子进程数


@dataclass
class ProcessResult:
    """子进程执行结果值对象：统一封装退出码、标准流、超时标志与耗时指标。"""

    # 进程退出码（0 通常代表成功；默认 -1 表示未正常启动或被强制终止）
    exit_code: int = -1
    # 截断后的标准输出文本
    stdout: str = ""
    # 截断后的标准错误文本
    stderr: str = ""
    # 是否因超过 timeout_seconds 被强制杀掉
    timed_out: bool = False
    # 实际执行耗时（毫秒），用于性能观测与账单/审计记录
    duration_ms: int = 0
    # 执行器层面产生的额外错误信息（如命令不在白名单、进程启动失败等）
    error: str | None = None


# 允许的命令白名单（采用 set 实现 O(1) 查找，只允许研发/构建/测试必需工具在沙箱中执行，拒绝 curl/bash/rm 等高危命令）
COMMAND_ALLOWLIST: set[str] = {
    "python",  # 运行 Python 脚本
    "pytest",  # 运行 Python 单元测试
    "flake8",  # Python 代码风格检查
    "mypy",  # Python 静态类型检查
    "ruff",  # 高性能 Python Linter/Formatter
    "pip",  # Python 包管理（受限于网络策略）
    "poetry",  # Python 依赖与虚拟环境管理
    "git",  # 版本控制（如查看 diff/status）
    "make",  # 构建脚本执行
    "npm",  # Node.js 包管理与脚本
    "pnpm",  # 高效 Node.js 包管理
    "npx",  # 运行本地 Node 可执行工具
}
