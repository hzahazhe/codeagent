"""
隔离工作区准备 ────────────────────────────────────────────────

Agent 改代码，绝对不能改用户的原始仓库。
所以每次运行都要先准备一份"隔离副本"：

    {workspace_root}/{run_id}/repo

准备方式优先级：
1. `git clone --local --no-hardlinks` —— 有 Git 时最快，且保留提交历史（能算 diff）；
2. 直接复制目录 —— 没有 Git 或 clone 失败时兜底；
3. 复制后 `git init` 并打一个 baseline 提交 —— 保证后续 diff / 回滚可用。

**为什么一定要 --no-hardlinks？**
Git 的本地克隆默认用硬链接来省磁盘和加速。
硬链接意味着两个路径指向同一份文件内容——
如果 Agent 用"原地写入"的方式改文件，用户的原始文件会被改掉。
`--no-hardlinks` 强制真实复制，从物理上隔离。

这个模块只负责"准备目录"，不做任何代码修改。
"""

# 启用延迟求值类型注解（PEP 563），允许在类型标注中使用现代联合类型语法
from __future__ import annotations

# 标准库 asyncio：用于通过 asyncio.to_thread 把阻塞的磁盘复制与子进程调用卸载到线程池，避免卡死事件循环
import asyncio
# 标准库 shutil：提供递归复制目录（copytree）和递归删除目录（rmtree）能力
import shutil
# 标准库 subprocess：安全地调用外部 git CLI 命令（禁用 shell=True 防命令注入）
import subprocess
# 标准库 Path：跨平台（Windows/Linux）路径操作对象
from pathlib import Path
# 标准库 UUID：用于 workspace_path_for 的入参类型标注
from uuid import UUID

# 导入全局配置单例（读取工作区根目录 settings.workspace_root）
from repoforge_core.shared.infrastructure.settings import settings


# 领域自定义异常：用于明确区分“工作区准备失败”与其他运行时错误，方便上层 runner 捕获并记录失败原因
class WorkspaceError(Exception):
    """工作区准备失败。"""


# 异步主入口：为指定 Run 准备物理隔离的独立仓库副本，具备幂等复用、Git Clone 优先与非 Git 兜底能力
async def prepare_workspace(
    source_path: str,
    run_id: str,
    base_revision: str | None = None,
) -> Path:
    """
    为一次运行准备隔离工作区，返回仓库目录。

    参数:
        source_path:   用户仓库的绝对路径（只读）
        run_id:        运行 ID，用作目录名
        base_revision: 要 checkout 的 commit（None 表示用默认分支最新提交）
    """
    # 展开用户家目录符号（~）并解析为规范化的绝对路径（消除相对路径和符号链接歧义）
    source = Path(source_path).expanduser().resolve()
    # 前置校验：如果用户配置的源仓库路径不存在或不是目录，立即快速失败（Fail-Fast）
    if not source.is_dir():
        raise WorkspaceError(f"仓库路径不存在: {source}")

    # 拼出当前 Run 专属隔离路径：{workspace_root}/{run_id}/repo
    dest = Path(settings.workspace_root) / str(run_id) / "repo"
    # 幂等性检查：若目标目录下已存在 .git，说明之前已成功初始化过（如审批恢复 resume_run 或任务重试场景）
    if (dest / ".git").exists():
        # 已经准备过（重试场景），直接复用，避免覆盖 Agent 此前已经写好的状态或重复拷贝耗费时间
        return dest

    # 递归创建父目录（{workspace_root}/{run_id}），exist_ok=True 确保目录已存在时不报错
    dest.parent.mkdir(parents=True, exist_ok=True)
    # 脏目录清理：若上次准备在中途崩溃留下了不完整目录（存在 dest 但无 .git），卸载到线程池清空再重建，避免阻塞事件循环
    if dest.exists():
        await asyncio.to_thread(shutil.rmtree, dest, True)

    # 策略 1（优先）：尝试使用 git clone --local --no-hardlinks 克隆，保留完整提交历史同时物理隔离文件
    cloned = await _git_clone(source, dest)
    # 策略 2（兜底）：若源目录不是 Git 仓库或 git clone 失败，退化为普通文件树拷贝
    if not cloned:
        # 使用 asyncio.to_thread 将阻塞型磁盘 IO（shutil.copytree）放到工作线程执行，不阻塞主协程事件循环
        await asyncio.to_thread(
            shutil.copytree,
            source,
            dest,
            # 拷贝时跳过常见体积庞大的依赖/构建缓存目录，显著提速并节省磁盘空间
            ignore=shutil.ignore_patterns("node_modules", "__pycache__", ".venv", "dist"),
        )
        # 在拷贝出的非 Git 目录中初始化本地仓库并打 baseline 提交，确保后续 git diff / 回滚功能正常工作
        await _git_init_baseline(dest)

    # 若指定了基准提交（如某个 commit SHA、分支或 tag），则静默切换到该版本，保证多轮评测或指定基线一致
    if base_revision:
        await _git(dest, ["checkout", "--quiet", base_revision])

    # 边界情况兜底：例如克隆了一个刚 git init 但尚无任何提交的空仓库时没有 HEAD，
    # 确保有一个可比较的 HEAD，否则后续 coding_agent 调 `git diff HEAD` 会失败
    if not await _has_head(dest):
        await _git_init_baseline(dest)

    # 返回就绪的隔离工作区仓库根目录，后续所有工具（read/edit/run_tests）都将被沙箱限制在此目录内
    return dest


# 异步清理函数：释放某次 Run 占用的全部工作区磁盘空间
async def discard_workspace(run_id: str) -> None:
    """丢弃工作区（归档或清理时调用）。"""
    # 定位到整个 Run 级目录 {workspace_root}/{run_id}（连同 repo 子目录一起删除）
    root = Path(settings.workspace_root) / str(run_id)
    # 仅在目录存在时删除；传 True 给 rmtree 的 ignore_errors 参数（兼容 Windows 下 .git 只读文件句柄偶发锁死），
    # 并卸载到线程池避免大量小文件删除阻塞事件循环
    if root.exists():
        await asyncio.to_thread(shutil.rmtree, root, True)


# ═════════════════════════════════════════════════════════════════
# Git 辅助
# ═════════════════════════════════════════════════════════════════


# 内部辅助：执行本地安全克隆，核心参数 --no-hardlinks 防止硬链接导致 Agent 写操作污染用户原始仓库
async def _git_clone(source: Path, dest: Path) -> bool:
    """本地克隆（强制真实复制，不用硬链接）。"""
    return await _run(
        # --quiet 抑制进度条噪声；--local 强制按本地路径优化；--no-hardlinks 禁用硬链接实现物理隔离
        ["git", "clone", "--quiet", "--local", "--no-hardlinks", str(source), str(dest)],
        # 在源目录的父目录中执行命令
        cwd=source.parent,
    )


# 内部辅助：在指定仓库目录下执行任意 git 子命令的薄封装
async def _git(repo: Path, args: list[str]) -> bool:
    # 使用列表解包将 "git" 与子参数拼接成 argv 列表，避免字符串拼接产生注入漏洞
    return await _run(["git", *args], cwd=repo)


# 内部辅助：检测仓库是否存在有效的 HEAD 提交引用（空仓库返回 False）
async def _has_head(repo: Path) -> bool:
    # git rev-parse --verify HEAD 在存在合法 HEAD 提交时退出码为 0，否则为非 0
    return await _run(["git", "rev-parse", "--verify", "HEAD"], cwd=repo)


# 内部辅助：为普通目录或空仓库初始化 Git 并提交基线快照，提供统一 diff/revert 基础设施
async def _git_init_baseline(repo: Path) -> None:
    """
    在非 Git 目录里建立 baseline 提交。

    这样 Agent 的修改依然可以生成 diff、可以回滚，
    只是没有"原始历史"而已。
    """
    # 初始化本地 .git 元数据目录
    await _git(repo, ["init", "--quiet"])
    # 在隔离仓库本地（local scope）写入提交者邮箱，防止宿主机/容器未配全局 git user.email 导致 commit 失败
    await _git(repo, ["config", "user.email", "agent@repoforge.local"])
    # 写入提交者名称，同样避免依赖宿主机全局 git 配置
    await _git(repo, ["config", "user.name", "RepoForge Agent"])
    # 将当前工作区所有文件加入暂存区
    await _git(repo, ["add", "-A"])
    # 创建名为 "baseline" 的基线提交，之后 Agent 的所有改动都可通过 git diff HEAD 精确量化
    await _git(repo, ["commit", "--quiet", "-m", "baseline"])


# 底层命令执行器：以无 shell、带超时、非阻塞协程的方式运行外部进程，返回是否成功（returncode == 0）
async def _run(argv: list[str], cwd: Path) -> bool:
    """执行 git 命令（无 shell、有超时），返回是否成功。"""

    # 同步内嵌函数：封装阻塞式的 subprocess.run，供 asyncio.to_thread 在工作线程中调用
    def _sync() -> bool:
        try:
            completed = subprocess.run(
                # 以参数列表而非拼接字符串传递命令
                argv,
                # 指定子进程工作目录
                cwd=str(cwd),
                # 捕获 stdout/stderr 避免子进程输出污染 Worker 主日志
                capture_output=True,
                # 硬超时 180 秒（3 分钟）：防止超大仓库克隆或异常卡死无限挂起 Worker
                timeout=180,
                # 不抛 CalledProcessError，由下方统一检查 returncode == 0
                check=False,
                # 安全关键：严禁经过系统 shell 解析，彻底杜绝参数中包含 `;` / `&&` / `$()` 引发的命令注入攻击
                shell=False,
            )
        # 捕获系统级错误（如宿主机未安装 git 导致 FileNotFoundError）或超时等子进程异常，统一视为执行失败
        except (OSError, subprocess.SubprocessError):
            return False
        # 仅当退出码严格为 0 时返回 True
        return completed.returncode == 0

    # 将同步子进程调用放入默认线程池执行，保持 Worker 异步事件循环高响应性
    return await asyncio.to_thread(_sync)


# 纯计算辅助函数：根据 run_id 推导隔离工作区路径，无任何磁盘副作用（适合只读查询或构造路径）
def workspace_path_for(run_id: UUID | str) -> Path:
    """计算工作区路径（不创建）。"""
    # 与 prepare_workspace 保持完全一致的目录约定：{workspace_root}/{run_id}/repo
    return Path(settings.workspace_root) / str(run_id) / "repo"
