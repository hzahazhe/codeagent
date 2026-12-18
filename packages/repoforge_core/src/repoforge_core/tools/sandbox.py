"""
安全进程执行 ───────────────────────────────────────────────────

Agent 有时必须运行外部命令（跑测试、git diff）。
这是整个系统里最危险的动作，所以所有命令都必须经过本模块。

五条硬规则：

1. **绝不使用 shell**：始终 `subprocess.run(argv, shell=False)`。
   一旦用 shell，`; rm -rf /` 这种注入就会生效。
2. **参数是数组，不是字符串**：调用方给 ["pytest", "-q"]，
   而不是 "pytest -q"，杜绝字符串拼接带来的注入面。
3. **只在指定工作目录内执行**：cwd 必须在隔离工作区内。
4. **必须有超时**：任何命令都要能被掐死，防止卡死 Worker。
5. **输出必须有上限**：测试输出可能几十 MB，不截断会撑爆事件表和模型上下文。

本模块用 `asyncio.to_thread` 包装同步的 subprocess：
这样在 Windows（ProactorEventLoop 限制）和 Celery 线程池里都能正常工作。
"""

from __future__ import annotations  # 延迟解析类型注解，支持在低版本兼容与前向引用中直接使用新式联合类型语法

import asyncio  # 异步调度模块，用于通过 asyncio.to_thread 在工作线程中安全执行阻塞式子进程调用
import os  # 操作系统接口，用于读取当前进程环境变量并按白名单过滤后透传给子进程
import shutil  # 高层文件/可执行程序查找工具，用于通过 shutil.which 解析可执行文件的真实绝对路径
import subprocess  # 子进程执行标准库，以 shell=False 方式安全启动外部进程并捕获标准输出/错误
import time  # 时间工具，用于通过 time.monotonic() 计算不受系统时钟跳变影响的精准耗时
from collections.abc import Sequence  # 抽象序列类型，接收 list/tuple 等任意有序参数数组
from dataclasses import dataclass, field  # 数据类装饰器及可变默认值工厂声明工具
from pathlib import Path  # 面向对象路径工具，跨平台处理路径拼接、目录校验与绝对路径解析


class CommandRejectedError(Exception):
    """命令被安全策略拒绝（不是执行失败，而是根本没让它跑）。"""


@dataclass(frozen=True)  # 设为不可变（frozen）值对象，防止上层审计或序列化阶段意外篡改命令执行结果
class ProcessOutcome:
    """一条命令的执行结果。"""

    exit_code: int  # 子进程退出码：0 表示成功，非 0 表示失败，-1 在本模块约定表示超时被强杀
    stdout: str  # 经解码与头尾截断后的标准输出文本
    stderr: str  # 经解码与头尾截断后的标准错误文本
    duration_ms: int  # 命令实际执行耗时（毫秒），用于性能监控与运行日志审计
    timed_out: bool = False  # 是否因超过 timeout_seconds 被强制终止
    truncated: bool = False  # stdout 或 stderr 原始输出是否超过上限并发生过截断

    @property
    def ok(self) -> bool:
        # 仅当退出码为 0 且未超时时才认定执行成功（双条件防止极端情况下退出码误判）
        return self.exit_code == 0 and not self.timed_out

    def to_dict(self) -> dict[str, object]:
        # 转换为纯基础类型字典，便于直接 JSON 序列化后返回给上层 ToolResult 或前端事件流
        return {
            "exit_code": self.exit_code,  # 原始进程退出码
            "ok": self.ok,  # 计算属性展开为布尔值，方便 LLM 与前端直接判断成败
            "timed_out": self.timed_out,  # 显式告知模型是否超时，辅助模型决定是否缩小测试范围
            "truncated": self.truncated,  # 告知上游日志是否不完整
            "duration_ms": self.duration_ms,  # 耗时统计（毫秒）
            "stdout": self.stdout,  # 截断后的标准输出
            "stderr": self.stderr,  # 截断后的标准错误
        }


# ── 环境变量白名单 ────────────────────────────────────────────────
# 只把"跑程序必需、且不含秘密"的变量传进子进程。
# 特别注意不要把任何 API Key / DATABASE_URL 泄漏给测试代码。
# 设计思路：采用"默认拒绝 + 白名单放行"而非黑名单剔除，因为业务新加的密钥变量容易漏进黑名单。
ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "PATH",  # 可执行文件搜索路径，定位 git / node / python 等工具必需
        "HOME",  # Unix/macOS 用户主目录（git/npm 等工具读取基础配置时依赖）
        "USERPROFILE",  # Windows 下的用户主目录等价变量
        "SYSTEMROOT",  # Windows 系统根目录（缺少它时 Python/网络栈/子进程初始化常会异常崩溃）
        "TEMP",  # Windows 临时目录路径，pytest 等工具创建临时文件必需
        "TMP",  # 跨平台常见临时目录变量
        "TMPDIR",  # POSIX/macOS 标准临时目录变量
        "LANG",  # 语言与字符集区域设置，避免命令行输出编码错乱
        "LC_ALL",  # 强制覆盖所有 locale 分类设置，保持命令输出格式稳定
        "PYTHONPATH",  # Python 模块搜索路径，支持项目内本地包导入
        "PYTHONIOENCODING",  # 控制 Python 标准流编码，防止 Windows 控制台默认 GBK 触发编码异常
        "PYTHONUTF8",  # 开启 Python UTF-8 模式（PEP 540），统一文件与流解码行为
        "VIRTUAL_ENV",  # 当前虚拟环境根目录，供子进程工具识别依赖环境
        "NODE_PATH",  # Node.js 模块搜索路径，支持前端测试脚本解析依赖
    }
)


@dataclass
class ProcessRunner:
    """
    受限的命令执行器。

    参数:
        cwd:        命令的工作目录（必须在隔离工作区内）
        allowlist:  允许执行的程序名集合（默认见 DEFAULT_ALLOWLIST）
        max_stdout: stdout 最多保留多少字符
        max_stderr: stderr 最多保留多少字符
    """

    cwd: Path  # 命令执行的固定工作目录，所有相对路径操作都被锚定在此目录内
    allowlist: frozenset[str] = field(  # 使用 default_factory 避免多个实例共享默认容器引用，并用 frozenset 保证 O(1) 查表且不可变
        default_factory=lambda: frozenset(
            {
                "python",  # Python 解释器（常用于 python -m pytest / unittest）
                "python3",  # Unix 系统常见的 Python 3 解释器名
                "pytest",  # Python 主流测试框架
                "py.test",  # pytest 历史兼容入口名
                "ruff",  # 高性能 Python Linter / Formatter
                "mypy",  # Python 静态类型检查器
                "git",  # 版本控制工具（用于 git diff / git status 等受控调用）
                "npm",  # Node.js 包管理与测试脚本运行器
                "pnpm",  # 高性能 Node.js 包管理器
                "npx",  # 临时执行本地 Node 包二进制的工具
                "node",  # Node.js 运行时
                "make",  # Makefile 构建与测试入口工具
            }
        )
    )
    max_stdout: int = 20_000  # 标准输出最大保留字符数（防超长日志撑爆数据库与 LLM 上下文窗口）
    max_stderr: int = 8_000  # 标准错误最大保留字符数（错误信息通常更紧凑，单独限额）

    async def run(
        self,
        argv: Sequence[str],
        timeout_seconds: int = 120,
        extra_env: dict[str, str] | None = None,
    ) -> ProcessOutcome:
        """
        执行一条命令。

        抛出:
            CommandRejectedError: 命令不在白名单 / cwd 不存在 / argv 为空
        """
        # 第 1 道校验：空参数数组无法确定要执行的程序，直接拒绝
        if not argv:
            raise CommandRejectedError("argv 为空")

        # 提取可执行程序名（argv[0]），并只取文件名部分（剥离绝对或相对目录前缀）转小写用于白名单比对
        program = str(argv[0])
        base = Path(program).name.lower()
        # 去掉 .exe 后缀再比对，兼容 Windows（如 python.exe -> python）
        if base.endswith(".exe"):
            base = base[: -len(".exe")]
        # 第 2 道校验：程序名必须命中白名单，拦截 bash/sh/powershell/curl/rm 等高危程序
        if base not in self.allowlist:
            raise CommandRejectedError(f"命令 {program} 不在白名单中，已拒绝执行。")

        # 第 3 道校验：将工作目录解析为真实绝对路径并确认其存在且为目录
        cwd = self.cwd.resolve()
        if not cwd.is_dir():
            raise CommandRejectedError(f"工作目录不存在: {cwd}")

        # 第 4 道校验：通过 PATH 查找程序真实路径；若调用方给了绝对路径（如 venv 里的 python），确保文件真实存在
        # 白名单程序必须能在系统里找到，避免奇怪的相对路径被执行
        resolved_program = shutil.which(program) or program
        if Path(resolved_program).is_absolute() and not Path(resolved_program).exists():
            raise CommandRejectedError(f"找不到可执行文件: {program}")

        # 第 5 道隔离：按环境变量白名单构建“干净环境”，彻底阻断宿主密钥泄露给被测代码
        env = {k: v for k, v in os.environ.items() if k in ENV_ALLOWLIST}
        env.setdefault("PYTHONIOENCODING", "utf-8")  # 若宿主未设编码，强制子进程 Python 以 UTF-8 输出
        # 禁止子进程缓冲输出与交互式提示（无 TTY 场景下交互等待会导致子进程一直卡到超时）
        env["PYTHONUNBUFFERED"] = "1"  # 关闭 Python 标准输出缓冲，确保超时前产生的日志也能及时刷新
        env["CI"] = "1"  # 绝大多数测试框架/CLI 识别 CI=1 后会自动关闭颜色动画与交互确认提示
        if extra_env:  # 允许调用方显式注入必要的非敏感附加环境变量
            env.update(extra_env)

        # 使用单调时钟记录起始时间，避免系统时间校时/回拨导致耗时出现负数或漂移
        started = time.monotonic()
        try:
            # 将阻塞的 subprocess.run 卸载到线程池中异步等待，既不阻塞 asyncio 事件循环，又规避 Windows 事件循环子进程兼容坑
            completed = await asyncio.to_thread(
                subprocess.run,
                [resolved_program, *argv[1:]],  # 使用解析后的可执行文件路径 + 原参数数组，不经任何字符串拼接
                cwd=str(cwd),  # 锁定子进程工作目录在隔离工作区内
                env=env,  # 仅透传清洗后的白名单环境变量
                capture_output=True,  # 同时捕获 stdout 和 stderr 字节流，不污染父进程终端/MCP stdio 通道
                timeout=timeout_seconds,  # 强制超时保护，超限后由 subprocess 终止子进程并抛出 TimeoutExpired
                check=False,  # 非 0 退出码不抛 CalledProcessError，因为测试失败本身也是合法业务结果
                shell=False,  # ← 绝不能改成 True（根除 OS Command Injection 注入风险的核心防线）
            )
        except subprocess.TimeoutExpired as exc:
            # 超时不是未捕获崩溃，而是收敛为结构化 ProcessOutcome，让模型看到已输出的日志并调整策略
            duration = int((time.monotonic() - started) * 1000)
            return ProcessOutcome(
                exit_code=-1,  # 约定 -1 表示超时终止
                stdout=_truncate(_decode(exc.stdout), self.max_stdout),  # 保留超时前已捕获的部分 stdout 便于定位卡死点
                stderr=_truncate(_decode(exc.stderr), self.max_stderr),  # 保留超时前已捕获的部分 stderr
                duration_ms=duration,  # 记录实际等待的毫秒数
                timed_out=True,  # 明确标记超时状态
            )

        # 正常结束（含测试失败返回非 0 退出码）：统计耗时并对输出执行容错解码与头尾截断
        duration = int((time.monotonic() - started) * 1000)
        stdout_raw = _decode(completed.stdout)  # 解码原始标准输出字节
        stderr_raw = _decode(completed.stderr)  # 解码原始标准错误字节
        return ProcessOutcome(
            exit_code=completed.returncode,  # 回传真实进程退出码
            stdout=_truncate(stdout_raw, self.max_stdout),  # 超长时按头尾保留策略截断 stdout
            stderr=_truncate(stderr_raw, self.max_stderr),  # 超长时按头尾保留策略截断 stderr
            duration_ms=duration,  # 总执行耗时（毫秒）
            truncated=len(stdout_raw) > self.max_stdout or len(stderr_raw) > self.max_stderr,  # 任一流发生截断即标记 True
        )


def _decode(data: bytes | str | None) -> str:
    """把子进程输出解码成字符串（清理 Windows 的编码差异）。"""
    if data is None:  # 超时或无输出时 subprocess 的 stdout/stderr 可能为 None，统一转为空串
        return ""
    if isinstance(data, str):  # 若上游已返回字符串（例如文本模式），直接透传
        return data
    # 使用 UTF-8 解码并用替代字符（\ufffd）处理非法字节，防止 Windows GBK 报错文本触发 UnicodeDecodeError
    return data.decode("utf-8", errors="replace")


def _truncate(text: str, limit: int) -> str:
    """保留头尾，中间省略——测试失败信息通常在结尾，头尾都要留。"""
    if len(text) <= limit:  # 未超限时原样返回，避免不必要的字符串切片开销
        return text
    head = int(limit * 0.6)  # 头部保留 60%：通常包含启动上下文与首个报错现场
    tail = limit - head - 40  # 尾部保留约 40%（预留约 40 字符给省略提示行）：通常包含 pytest 汇总与最终堆栈
    # 拼接头部 + 明确告知被截断字符数的提示 + 尾部，让 LLM 清楚知道中间有内容被省略
    return f"{text[:head]}\n... [已截断 {len(text) - limit} 字符] ...\n{text[-tail:]}"
