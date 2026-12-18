"""
内置工具的真实实现 ────────────────────────────────────────────

`tools/registry.py` 只描述"工具长什么样"，
本模块负责"工具到底怎么干活"。

一个执行器实例绑定到**一个工作区根目录**，所有路径都被限制在它内部：

    executor = WorkspaceToolExecutor(root=workspace.repo_path, read_only=False)
    result = await executor("repository.read_file", {"path": "src/app.py"})

为什么工具执行器要单独一层？
- Harness 只关心 "调用 → 拿结果"，不懂 Git、不懂路径；
- 路径安全和命令安全集中在这里，只有一处需要审计；
- 换成 MCP 远程工具时，只要换一个实现同样 `__call__` 的对象。

安全设计（与 docs 中"安全默认值"对应）:
1. 所有路径 resolve() 后必须仍在 root 内（防 ../ 与符号链接逃逸）；
2. 读取跳过二进制与超大文件；
3. 写入前检查是否命中禁止清单（.git/config、.env 等）；
4. 命令只能通过白名单 + 参数数组执行（见 sandbox.py）；
5. 返回值统一限长，避免撑爆模型上下文。
"""

from __future__ import annotations  # 延迟求值类型注解，支持新式联合类型语法并避免前向引用问题

import ast  # Python 抽象语法树标准库，用于 repository.get_symbol 精准解析类/函数定义及签名
import json  # JSON 序列化库，用于将工具返回结果转成紧凑字符串喂给大模型
import re  # 正则表达式库，用于代码搜索与非 Python 语言的符号定义兜底匹配
import sys  # 获取当前进程 Python 解释器路径 sys.executable，作为工作区测试解释器的兜底项
import time  # 单调时钟 time.monotonic()，用于精确统计每次工具调用的耗时（毫秒）
from dataclasses import dataclass, field  # 数据类装饰器及内部私有缓存字段声明
from pathlib import Path  # 面向对象路径库，负责跨平台路径解析、resolve() 防逃逸与读写操作
from typing import Any  # 动态入参/出参 JSON 结构的类型注解

# 引入受限子进程沙箱与策略拒绝异常，所有外部命令（git / pytest 等）统一收口到 sandbox 层审计
from repoforge_core.tools.sandbox import CommandRejectedError, ProcessRunner

# ── 常量 ──────────────────────────────────────────────────────────

# 遍历时跳过的目录（噪声 + 体积大）
# 使用 frozenset 保证不可变且成员判断为 O(1) 哈希查找，在 os.walk 剪枝时极大提升性能
NOISE_DIRS: frozenset[str] = frozenset(
    {
        ".git",  # Git 内部对象库，文件数极多且不应被当成业务代码搜索
        ".hg",  # Mercurial 版本控制元目录
        ".svn",  # Subversion 版本控制元目录
        "node_modules",  # 前端第三方依赖树，常含数万小文件，不跳过会拖垮遍历
        ".venv",  # Python 项目本地虚拟环境（点前缀惯例）
        "venv",  # Python 常见虚拟环境目录名
        "env",  # 另一种常见 Python 虚拟环境目录名
        "__pycache__",  # Python 字节码缓存目录
        ".mypy_cache",  # mypy 类型检查缓存
        ".ruff_cache",  # ruff 静态检查缓存
        ".pytest_cache",  # pytest 运行缓存
        "dist",  # 构建打包产物目录
        "build",  # 编译/构建中间产物目录
        ".next",  # Next.js 构建输出缓存
        ".nuxt",  # Nuxt.js 构建输出缓存
        "target",  # Rust/Maven 等构建产物目录
        "coverage",  # 测试覆盖率报告目录
        ".pnpm-store",  # pnpm 本地依赖存储目录
        ".idea",  # JetBrains IDE 工程配置目录
        ".vscode",  # VS Code 编辑器本地配置目录
        "site-packages",  # Python 第三方包安装目录
    }
)

# 读取时跳过的二进制/大文件后缀（避免读入乱码撑爆上下文或触发无意义扫描）
BINARY_SUFFIXES: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".pdf",
        ".zip",
        ".gz",
        ".tar",
        ".whl",
        ".exe",
        ".dll",
        ".so",
        ".dylib",
        ".pyc",
        ".woff",
        ".woff2",
        ".ttf",
        ".mp4",
        ".mp3",
        ".sqlite",
        ".db",
    }
)

# 写入时禁止触碰的文件（相对路径片段）
# 纵深防御：即使路径落在工作区内部，也禁止 Agent 篡改 Git 钩子/配置（防提权执行）或覆盖环境变量与私钥文件
FORBIDDEN_WRITE_FRAGMENTS: tuple[str, ...] = (
    ".git/config",  # 篡改 Git 配置可能注入恶意 core.fsmonitor / core.sshCommand
    ".git/hooks",  # 写入 Git hook 会在后续 git 操作时触发任意脚本执行
    "/.env",  # 防止覆盖或篡改项目敏感环境变量文件（加前导 `/` 匹配根或子目录下的 .env）
    ".env.local",  # 本地环境覆盖配置
    "id_rsa",  # SSH RSA 私钥文件
    "id_ed25519",  # SSH Ed25519 私钥文件
)

MAX_READ_BYTES = 2 * 1024 * 1024  # 单文件最多读 2 MB（防读取超大日志/数据文件导致内存暴涨 OOM）
MAX_WRITE_BYTES = 1 * 1024 * 1024  # 单次写入最多 1 MB（防模型幻觉输出死循环写爆磁盘）

# 测试命令档案：profile 名 → argv 模板（targets 会追加在末尾）
#
# `-p no:cacheprovider` 是刻意加的：不加的话 pytest 会在被改的仓库里
# 生成 `.pytest_cache/`，这个目录随后会出现在 `workspace.list_changes` 里，
# 变成一堆跟本次改动无关的噪音。
COMMAND_PROFILES: dict[str, list[str]] = {
    "pytest": ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"],  # 标准安静模式 pytest（禁用缓存插件防污染工作区）
    "pytest-quiet": [  # 更精简的 pytest 输出（连头部环境信息都隐藏，节省 LLM 上下文 token）
        "python",
        "-m",
        "pytest",
        "-q",
        "--no-header",
        "-p",
        "no:cacheprovider",
    ],
    "unittest": ["python", "-m", "unittest"],  # Python 标准库内置单测运行器
    "npm-test": ["npm", "test", "--silent"],  # Node.js 项目测试入口（静默模式降噪）
    "make-test": ["make", "test"],  # 基于 Makefile 的通用项目测试入口
}


class ToolError(Exception):
    """工具执行失败（可预期的错误，会作为观察结果返回给模型）。"""


# ═════════════════════════════════════════════════════════════════
# 结果对象
# ═════════════════════════════════════════════════════════════════


@dataclass
class ToolResult:
    """
    统一的工具返回结构。

    `ok=False` 不是系统崩溃，而是"这个工具没干成"，
    模型仍然可以读到 error 并调整策略，所以照样返回给它。
    """

    tool: str  # 本次执行的工具名（如 `repository.read_file`），便于日志关联与前端展示
    ok: bool  # 执行是否成功：True 时读取 data，False 时读取 error
    data: Any = None  # 成功时的结构化业务载荷
    error: str | None = None  # 失败时的可读错误说明（喂给模型用于纠错重试）
    duration_ms: int = 0  # 工具耗时（毫秒），用于可观测性指标与慢工具排查

    def to_dict(self) -> dict[str, Any]:
        # 组装统一"结果信封"：始终携带 tool / ok / duration_ms 三个公共元字段
        payload: dict[str, Any] = {
            "tool": self.tool,
            "ok": self.ok,
            "duration_ms": self.duration_ms,
        }
        if self.ok:  # 成功只附带 data，不发无意义的 error=None，保持传输紧凑省 token
            payload["data"] = self.data
        else:  # 失败只附带 error，语义清晰互斥
            payload["error"] = self.error
        return payload

    def to_model_text(self, limit: int = 12_000) -> str:
        """
        转成喂给模型的紧凑文本。

        JSON 比 Python repr 更省 token，也更稳定（模型见过更多 JSON）。
        """
        # ensure_ascii=False 保留中文原文（比 \uXXXX 更省 token 且更易读）；default=str 兜底 Path 等非标类型防序列化崩掉
        text = json.dumps(self.to_dict(), ensure_ascii=False, default=str)
        if len(text) > limit:  # 上下文预算保护：超过阈值直接硬截断并附带原始长度提示
            return text[:limit] + f"\n... [结果已截断，原长 {len(text)} 字符]"
        return text


# ═════════════════════════════════════════════════════════════════
# 执行器
# ═════════════════════════════════════════════════════════════════


@dataclass
class WorkspaceToolExecutor:
    """
    绑定到某个工作区目录的工具执行器。

    参数:
        root:       工作区仓库根目录（读写都发生在这里）
        read_only:  只读模式（代码问答场景），任何写操作直接拒绝
        max_results: 搜索结果条数上限
    """

    root: Path  # 隔离工作区根目录，所有路径解析与子进程 cwd 都被锚定在此目录下
    read_only: bool = False  # 只读保护开关：开启后拦截 _WRITE_TOOLS 中的所有写文件/打补丁动作
    max_results: int = 60  # 搜索类工具返回条数的硬上限，防止调用方传极大 limit 撑爆上下文
    # 懒加载缓存的 ProcessRunner 实例：init=False 不暴露为构造参数，repr=False 避免打印杂乱对象信息
    _runner: ProcessRunner | None = field(default=None, init=False, repr=False)

    # ── 公共入口 ────────────────────────────────────────────────

    async def __call__(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """
        执行一个工具（Harness 调用的就是这个签名）。

        所有异常都被收敛成 ToolResult，绝不让异常穿透到 Agent Loop——
        因为"工具失败"本身是一条有效信息，模型应该看到它并重试。
        """
        started = time.monotonic()  # 记录单调起始时间，用于计算精确执行耗时
        try:
            # 1. 从分发路由表中查找对应工具处理器
            handler = self._handlers().get(tool_name)
            if handler is None:  # 未实现的工具名直接归为预期内 ToolError
                raise ToolError(f"未实现的工具: {tool_name}")

            # 2. 只读模式防线：即便是上层策略误放行，执行器底层仍做二次兜底拦截（纵深防御）
            if self.read_only and tool_name in _WRITE_TOOLS:
                raise ToolError(f"当前为只读模式，不能执行 {tool_name}")

            # 3. 执行实际工具逻辑并封装为成功信封返回
            data = await handler(arguments)
            return ToolResult(
                tool=tool_name,
                ok=True,
                data=data,
                duration_ms=int((time.monotonic() - started) * 1000),
            ).to_dict()

        except (ToolError, CommandRejectedError, PermissionError) as exc:
            # 可预期的业务/安全/权限类失败：直接返回简洁错误消息，便于 LLM 理解原因并调整参数
            return ToolResult(
                tool=tool_name,
                ok=False,
                error=str(exc),
                duration_ms=int((time.monotonic() - started) * 1000),
            ).to_dict()
        except Exception as exc:  # noqa: BLE001 - 工具边界必须兜住全部异常
            # 未预期的运行时异常（如 OSError / ValueError 等）：附带异常类名收敛返回，防止整个 Agent Loop 崩溃
            return ToolResult(
                tool=tool_name,
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
                duration_ms=int((time.monotonic() - started) * 1000),
            ).to_dict()

    # ── 内部：路径与文件遍历 ────────────────────────────────────

    def _resolve(self, relative: str) -> Path:
        """
        把相对路径解析成绝对路径，并做"容器检查"。

        resolve() 会消除 `..` 和符号链接，然后我们用 relative_to()
        确认结果仍落在 root 内部。这一层是防路径逃逸的关键，
        不能只靠字符串 startswith 判断（`/root_evil` 会骗过它）。
        """
        root = self.root.resolve()  # 规范化工作区根目录（消除相对路径与符号链接）
        target = (root / relative).resolve()  # 拼接用户传入路径并解析真实落盘位置（若 relative 为绝对路径，Path `/` 也会正确处理并在下一步被拦下）
        try:
            target.relative_to(root)  # 严格校验 target 是否为 root 或其子路径；越界则抛出 ValueError
        except ValueError as exc:
            raise ToolError(f"路径逃逸：{relative} 指向工作区之外") from exc
        return target  # 校验通过，返回安全的真实绝对路径

    def _iter_files(self, glob_pattern: str = "*", max_files: int = 4000):
        """
        遍历工作区内的文件（跳过噪声目录与超大目录）。

        注意：这里用 os.walk 而不是 Path.rglob，因为需要在目录层级剪枝，
        rglob("**/*") 在 node_modules 上会慢到不可接受。
        """
        import os  # 局部导入 os（使用其目录遍历与原地剪枝能力）

        root = self.root.resolve()  # 从规范化根目录开始遍历
        count = 0  # 已产出文件计数器，配合 max_files 防止巨型仓库拖死搜索
        for dirpath, dirnames, filenames in os.walk(root):
            # 关键技巧：原地切片修改 `dirnames[:]` 会通知 os.walk 直接跳过这些子目录，绝不递归进入 node_modules/.git
            dirnames[:] = [d for d in dirnames if d not in NOISE_DIRS]
            for name in filenames:  # 遍历当前目录下的普通文件
                if not _glob_match(name, glob_pattern):  # 不符合文件名通配符则跳过
                    continue
                yield Path(dirpath) / name  # 惰性生成器按需产出路径，节省内存并支持调用方提前 break
                count += 1
                if count >= max_files:  # 达到最大遍历保护阈值立即停止，保证响应时间可控
                    return

    def _read_text(self, path: Path) -> str:
        """安全读取文本文件：跳过二进制、超大文件、编码异常。"""
        # 第 1 道防线：按扩展名拦截常见图片/压缩包/可执行文件等二进制资源
        if path.suffix.lower() in BINARY_SUFFIXES:
            raise ToolError(f"{path.name} 是二进制文件，不予读取")
        # 第 2 道防线：先 stat 检查文件字节数再读入内存，避免直接 read_text 把几百 MB 文件加载进内存引发 OOM
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise ToolError(f"无法访问 {path}: {exc}") from exc
        if size > MAX_READ_BYTES:
            raise ToolError(f"{path.name} 体积 {size} 字节，超过单文件读取上限")
        # 第 3 道防线：统一按 UTF-8 读取并用 errors="replace" 宽容处理偶发非法字节，不因编码问题崩溃
        return path.read_text(encoding="utf-8", errors="replace")

    def _rel(self, path: Path) -> str:
        """把绝对路径转成相对工作区的 POSIX 风格路径（跨平台一致，统一用 `/` 分隔）。"""
        try:
            # 始终返回相对路径而不是暴露宿主机绝对路径，既省 token 又避免泄露服务器目录结构
            return path.resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError:  # 极端情况下若不在 root 下，降级仅返回文件名兜底
            return path.name

    # ── 内部：命令执行 ──────────────────────────────────────────

    def _process_runner(self) -> ProcessRunner:
        # 懒加载（Lazy Initialization）模式：仅当调用 git/pytest 等需要子进程的工具时才创建并复用 ProcessRunner
        if self._runner is None:
            self._runner = ProcessRunner(cwd=self.root)
        return self._runner

    def _python_for_workspace(self) -> str:
        """
        选出"该用哪个 Python 解释器跑这个工作区的测试"。

        优先级：
        1. 工作区自带的虚拟环境（说明这是被测项目自己的依赖集）
        2. 当前进程的解释器（也就是 repoforge 自己所在的 venv，
           里面一定有 pytest，因此至少不会出现 "No module named pytest"）

        为什么不用 PATH 上的 `python`：
        PATH 上的那个 python 很可能是个"干净"的系统解释器，
        既没装被测项目的依赖、也没装 pytest。用它跑测试的结果是
        一条毫无意义的 "No module named pytest"，
        而 Agent 会把它当成"代码有问题"，然后开始瞎改代码。
        """
        # 按主流约定顺序枚举工作区内可能存在的跨平台虚拟环境解释器路径
        candidates = (
            ".venv/Scripts/python.exe",  # Windows（.venv 目录）
            ".venv/bin/python",  # macOS / Linux（.venv 目录）
            "venv/Scripts/python.exe",  # Windows（venv 目录）
            "venv/bin/python",  # macOS / Linux（venv 目录）
        )
        for rel in candidates:  # 依次探测工作区是否自带虚拟环境
            candidate = self.root / rel
            if candidate.exists():  # 命中项目专属 venv 时优先返回，保证被测项目的第三方依赖完整可用
                return str(candidate)
        return sys.executable  # 工作区没有独立 venv 时，兜底复用当前宿主进程解释器

    # ── 工具实现 ────────────────────────────────────────────────

    def _handlers(self) -> dict[str, Any]:
        # 分发路由表（Dispatch Table）：把外部工具名映射到当前实例的异步处理方法，避免臃肿的 if/elif 链
        return {
            "repository.get_structure": self._get_structure,
            "repository.search_files": self._search_files,
            "repository.search_code": self._search_code,
            "repository.read_file": self._read_file,
            "repository.get_symbol": self._get_symbol,
            "repository.get_diff": self._get_diff,
            "workspace.write_file": self._write_file,
            "workspace.edit_file": self._edit_file,
            "workspace.apply_patch": self._apply_patch,
            "workspace.list_changes": self._list_changes,
            "workspace.run_tests": self._run_tests,
        }

    async def _get_structure(self, args: dict[str, Any]) -> dict[str, Any]:
        """输出目录树（缩进文本 + 结构化列表两种形态）。"""
        # 解析可选参数并提供稳健默认值
        base_rel = str(args.get("path") or ".")  # 起始子路径，默认从工作区根开始
        max_depth = int(args.get("max_depth") or 3)  # 最大递归深度，默认 3 层
        max_entries = int(args.get("max_entries") or 200)  # 最大条目数，防大仓库刷屏

        base = self._resolve(base_rel)  # 路径规范化与逃逸校验
        if not base.exists():  # 目标路径不存在则给出明确提示
            raise ToolError(f"路径不存在: {base_rel}")
        if base.is_file():  # 若模型不小心对单个文件调了 get_structure，优雅返回文件元信息而非报错
            return {"path": self._rel(base), "type": "file"}

        lines: list[str] = []  # 存放人类/大模型易读的缩进树文本行
        entries: list[dict[str, str]] = []  # 存放便于程序化消费的结构化条目列表

        def walk(directory: Path, depth: int) -> None:
            # 递归终止条件：超过深度限制或条目已达上限即停止展开
            if depth > max_depth or len(entries) >= max_entries:
                return
            try:
                # 排序规则：(p.is_file(), p.name.lower()) 让目录（False=0）排在文件（True=1）前面，同组按字母序排列
                children = sorted(directory.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
            except OSError:  # 遇到无权限读取的子目录时静默跳过，不中断整棵树遍历
                return
            for child in children:
                if len(entries) >= max_entries:  # 循环中再次检查上限，防止单目录文件过多突破限额
                    return
                if child.is_dir() and child.name in NOISE_DIRS:  # 跳过 .git / node_modules 等噪声目录
                    continue
                kind = "dir" if child.is_dir() else "file"  # 判定节点类型
                entries.append({"path": self._rel(child), "type": kind})  # 记录结构化条目
                # 用 2 空格 × depth 表示层级缩进，目录末尾加 `/` 视觉区分
                lines.append(f"{'  ' * depth}{child.name}{'/' if kind == 'dir' else ''}")
                if kind == "dir":  # 目录节点继续深度优先递归展开
                    walk(child, depth + 1)

        walk(base, 0)  # 从第 0 层启动递归遍历
        return {
            "root": self._rel(base),  # 本次遍历起点相对路径
            "tree": "\n".join(lines),  # 缩进目录树字符串
            "entries": entries,  # 结构化文件/目录清单
            "truncated": len(entries) >= max_entries,  # 告知模型结果是否因超限被截断，方便其钻取子目录
        }

    async def _search_files(self, args: dict[str, Any]) -> dict[str, Any]:
        """按文件名查找（纯文件名匹配，不读内容，速度快、适合初步定位文件）。"""
        query = str(args.get("query") or "").strip()  # 提取并裁剪首尾空白
        if not query:
            raise ToolError("query 不能为空")
        # 取用户期望上限与执行器全局 max_results 的较小值，双重兜底防超长返回
        limit = min(int(args.get("limit") or 20), self.max_results)

        # 智能通配符包装：若用户已输入 glob 符号（* / ? / [）则原样使用，否则自动变模糊子串匹配 `*query*`
        pattern = query if any(ch in query for ch in "*?[") else f"*{query}*"
        hits: list[str] = []  # 命中文件相对路径列表
        for path in self._iter_files("*"):  # 遍历全部非噪声文件
            if len(hits) >= limit:  # 达到条数上限提前结束遍历
                break
            if path.name.lower() == pattern.lower().strip("*"):
                # 精确同名优先置顶，提升大模型首屏看到正确文件的概率
                hits.insert(0, self._rel(path))  # 精确同名优先
            elif _glob_match(path.name, pattern):  # 其余符合通配符的文件按序追加
                hits.append(self._rel(path))
        return {"query": query, "count": len(hits), "files": hits[:limit]}

    async def _search_code(self, args: dict[str, Any]) -> dict[str, Any]:
        """
        在文件内容里检索（类似 grep）。

        实现要点：
        - 只在 glob 限定的文件里搜，避免扫全仓库；
        - 命中条数有上限，防止一个常见词返回上万行；
        - 返回值带行号，方便模型后续精确 read_file。
        """
        query = str(args.get("query") or "")  # 检索关键字（保留内部空格，不强行 strip，允许搜带缩进代码）
        if not query:
            raise ToolError("query 不能为空")
        glob_pattern = str(args.get("glob") or "*")  # 文件名过滤通配符（如 `*.py`）
        use_regex = bool(args.get("regex"))  # 是否按正则表达式模式编译
        limit = min(int(args.get("limit") or 40), self.max_results)  # 命中总行数上限

        # 预编译正则对象：循环内复用 matcher.search 避免重复编译开销
        if use_regex:
            try:
                matcher = re.compile(query)  # 正则模式保留模型指定的大小写与元字符语义
            except re.error as exc:  # 模型写出非法正则时转为可读 ToolError，方便其自我修正
                raise ToolError(f"正则表达式无效: {exc}") from exc
        else:
            # 字面量模式：用 re.escape 转义所有正则元字符，并默认忽略大小写提升召回率
            matcher = re.compile(re.escape(query), re.IGNORECASE)

        matches: list[dict[str, Any]] = []  # 命中记录列表
        scanned = 0  # 实际扫描的文件数（用于可观测性与性能排查）
        for path in self._iter_files(glob_pattern):
            if len(matches) >= limit:  # 达到全局命中上限，立刻停止扫描剩余文件
                break
            if path.suffix.lower() in BINARY_SUFFIXES:  # 快速跳过二进制后缀，避免无谓的 stat 调用
                continue
            scanned += 1
            try:
                content = self._read_text(path)  # 安全读取文本（超大文件等会抛 ToolError）
            except ToolError:  # 单个文件不可读/超大时跳过，不影响其他文件的检索
                continue
            for lineno, line in enumerate(content.splitlines(), start=1):  # 1-based 行号遍历
                if matcher.search(line):
                    matches.append(
                        {
                            "path": self._rel(path),  # 命中文件相对路径
                            "line": lineno,  # 精确 1-based 行号，方便后续衔接 read_file(start_line, end_line)
                            "text": line.strip()[:300],  # 截断单行最多 300 字符，防压缩后的 minified JS 单行几万字撑爆上下文
                        }
                    )
                    if len(matches) >= limit:  # 文件内命中数已满上限时立即跳出内层循环
                        break
        return {
            "query": query,
            "glob": glob_pattern,
            "scanned_files": scanned,
            "count": len(matches),
            "matches": matches,
        }

    async def _read_file(self, args: dict[str, Any]) -> dict[str, Any]:
        """读取文件（带行号区间，便于模型精读大文件片段并准确引用行号）。"""
        rel = str(args.get("path") or "")  # 目标文件相对路径
        if not rel:
            raise ToolError("path 不能为空")
        # 边界保护：起始行至少为 1；结束行默认 400 且不小于 start（防止出现 start > end 返回空切片）
        start = max(int(args.get("start_line") or 1), 1)
        end = max(int(args.get("end_line") or 400), start)

        path = self._resolve(rel)  # 路径规范化与防逃逸检查
        if not path.is_file():  # 确认目标存在且为普通文件（不是目录）
            raise ToolError(f"文件不存在: {rel}")

        content = self._read_text(path)  # 安全读取文本内容
        lines = content.splitlines()  # 跨平台按行拆分为列表（兼容 \n 与 \r\n）
        total = len(lines)  # 文件总行数
        end = min(end, total)  # 将结束行号钳位在文件实际总行数内
        chunk = lines[start - 1 : end]  # 1-based 行号转 0-based Python 切片（左闭右开恰好取到第 end 行）

        return {
            "path": self._rel(path),
            "start_line": start,
            "end_line": end,
            "total_lines": total,
            # 每行前拼接 5 位右对齐行号与竖线分隔符，方便模型定位上下文与编写精准 edit_file
            "content": "\n".join(f"{start + i:>5} | {line}" for i, line in enumerate(chunk)),
            "truncated": end < total,  # 提示模型文件后面还有未读内容，需要时可翻页继续读
        }

    async def _get_symbol(self, args: dict[str, Any]) -> dict[str, Any]:
        """
        查找符号定义。

        对 Python 用 AST 精确解析（能拿到类/函数/方法及签名）；
        其它语言退化为正则匹配（`def` / `class` / `function` / `fn`）。
        这不是完整的代码索引，但足够让 Agent 快速定位入口。
        """
        symbol = str(args.get("symbol") or "").strip()  # 待检索符号名（如类名或函数名）
        if not symbol:
            raise ToolError("symbol 不能为空")
        sub_path = str(args.get("path") or ".")  # 限定检索的子目录，默认全工作区

        base = self._resolve(sub_path)  # 对子目录同样做防逃逸校验
        # 多语言定义声明的兜底正则：匹配行首常见定义关键字 + 单词边界精确锚定的目标符号名
        pattern = re.compile(
            rf"^\s*(?:async\s+)?(?:def|class|function|func|fn|public|private|protected)\b[^\n]*\b{re.escape(symbol)}\b"
        )
        definitions: list[dict[str, Any]] = []  # 收集命中的符号定义元信息

        # ── 第一阶段：Python AST 精确解析（无视注释与字符串中的伪同名干扰）──
        for path in self._iter_files("*.py"):
            if not _is_relative_to(path, base):  # 仅扫描限定子目录内的文件
                continue
            try:
                tree = ast.parse(self._read_text(path))  # 解析源码生成 AST 语法树
            except (SyntaxError, ToolError):  # 跳过存在语法错误（如正处于半编辑态）或不可读的脚本
                continue
            for node in ast.walk(tree):  # 遍历语法树所有节点（包含顶层定义与类内嵌套方法）
                name = getattr(node, "name", None)  # 仅 FunctionDef / AsyncFunctionDef / ClassDef 等节点带 name 属性
                if name != symbol or not isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                ):
                    continue
                definitions.append(
                    {
                        "path": self._rel(path),  # 定义所在文件
                        "line": node.lineno,  # AST 精确给出的 1-based 定义起始行号
                        "kind": type(node).__name__,  # 节点类型（FunctionDef / AsyncFunctionDef / ClassDef）
                        "signature": _signature_of(node),  # 还原人类可读的参数/返回类型/继承列表签名
                        "docstring": (ast.get_docstring(node) or "")[:300],  # 截取前 300 字符文档字符串帮助模型快速理解职责
                    }
                )
            if len(definitions) >= 10:  # 同名定义最多返回 10 处，避免常见名（如 __init__/run）返回过多结果
                break

        # ── 第二阶段：其它语言（JS/TS/Go/Rust/Java 等）正则兜底 ──
        if not definitions:
            for path in self._iter_files("*"):
                if path.suffix == ".py" or path.suffix.lower() in BINARY_SUFFIXES:  # 跳过已查过的 .py 与二进制文件
                    continue
                if not _is_relative_to(path, base):  # 仍严格限定在用户指定的 sub_path 下
                    continue
                try:
                    content = self._read_text(path)
                except ToolError:
                    continue
                for lineno, line in enumerate(content.splitlines(), start=1):
                    if pattern.search(line):
                        definitions.append(
                            {
                                "path": self._rel(path),
                                "line": lineno,
                                "kind": "declaration",  # 正则兜底统一标记为 declaration
                                "signature": line.strip()[:200],  # 直接截取声明行作为简要签名
                                "docstring": "",  # 非 AST 模式不强行解析多语言注释
                            }
                        )
                        break  # 每个非 Python 文件命中首个定义后即切下一个文件，提升搜索广度
                if len(definitions) >= 10:  # 同样最多收集 10 条定义
                    break

        return {"symbol": symbol, "count": len(definitions), "definitions": definitions}

    async def _get_diff(self, args: dict[str, Any]) -> dict[str, Any]:
        """查看工作区相对基准的 diff（Read 级工具，因为只读 Git）。"""
        sub_path = str(args.get("path") or ".")  # 可选限定路径，默认查看整个工作区 diff
        max_bytes = int(args.get("max_bytes") or 200_000)  # diff 文本返回上限，防超大变更撑爆上下文

        # `--no-color` 去除 ANSI 颜色转义序列（干净省 token）；`--` 明确分隔选项与路径，防止形如 `-foo` 的路径被 git 误当成命令行参数（参数注入防护）
        outcome = await self._process_runner().run(
            ["git", "diff", "--no-color", "--", sub_path], timeout_seconds=30
        )
        diff = outcome.stdout  # 取出 diff 文本
        truncated = len(diff) > max_bytes  # 标记是否超过字节/字符截断上限
        return {
            "diff": diff[:max_bytes],  # 返回限长后的 diff 内容
            "size": len(diff),  # 原始 diff 长度，方便调用方评估变更规模
            "truncated": truncated,  # 是否发生截断
            "exit_code": outcome.exit_code,  # git 退出码
            "stderr": outcome.stderr[:1000],  # 截断后的错误输出（如非 git 仓库提示）
        }

    async def _write_file(self, args: dict[str, Any]) -> dict[str, Any]:
        """整体写文件（在隔离工作区内，适合新建文件或短小文件覆写）。"""
        rel = str(args.get("path") or "")  # 目标文件相对路径
        content = args.get("content")  # 待写入的完整文本内容
        # 1. 入参合法性与体积上限校验
        if not rel:
            raise ToolError("path 不能为空")
        if not isinstance(content, str):
            raise ToolError("content 必须是字符串")
        if len(content.encode("utf-8")) > MAX_WRITE_BYTES:  # 按 UTF-8 实际字节数限制单次写入体积
            raise ToolError(f"内容超过 {MAX_WRITE_BYTES} 字节上限")

        # 2. 敏感文件保护检查：先统一路径分隔符为 `/` 并转小写，防止 Windows `\` 或大小写变形绕过黑名单片段
        normalized = rel.replace("\\", "/").lower()
        if any(frag in f"/{normalized}" for frag in FORBIDDEN_WRITE_FRAGMENTS):
            raise ToolError(f"禁止写入受保护文件: {rel}")

        # 3. 路径逃逸检查与目标类型校验
        path = self._resolve(rel)
        if path.is_dir():  # 防止把目录路径当文件写入触发异常
            raise ToolError(f"{rel} 是目录，不能当作文件写入")

        # 4. 自动补建缺失的父目录并落盘写入，同时记录写入前后字节大小供审计
        path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.exists()  # 记录是新建还是覆写已有文件
        previous_size = path.stat().st_size if existed else 0  # 覆写前的原文件大小
        path.write_text(content, encoding="utf-8")  # 统一以 UTF-8 编码写盘

        return {
            "path": self._rel(path),  # 相对工作区的标准路径
            "created": not existed,  # True 表示新建文件，False 表示覆写已有文件
            "previous_size": previous_size,  # 写入前字节数
            "new_size": path.stat().st_size,  # 写入后最新字节数
        }

    async def _edit_file(self, args: dict[str, Any]) -> dict[str, Any]:
        """
        精准局部替换工具（Search-and-Replace，对应一线 Claude Code / Cursor 的核心改码范式）。

        相比 `write_file`（大模型重写大文件易漏行截断）和 `apply_patch`（模型极易算错 unified diff 行号），
        只需给出唯一的 `old_text` 与 `new_text` 即可安全修改，显著提升真实 LLM 改代码的一次成功率。
        """
        rel = str(args.get("path") or "")  # 目标文件相对路径
        old_text = args.get("old_text")  # 待匹配的原始代码片段（要求精确匹配含缩进）
        new_text = args.get("new_text")  # 替换后的新代码片段
        replace_all = bool(args.get("replace_all", False))  # 是否允许全局替换所有命中处（默认 False 强制唯一匹配）

        # ── 1. 基础入参合法性校验 ──────────────────────────────
        if not rel:
            raise ToolError("path 不能为空")
        if not isinstance(old_text, str) or not old_text:
            raise ToolError("old_text 必须是非空字符串")
        if not isinstance(new_text, str):
            raise ToolError("new_text 必须是字符串")
        if old_text == new_text:  # 拦截无意义空操作，节省工具调用并提示模型反思
            raise ToolError("old_text 与 new_text 完全一致，未发生修改")

        # ── 2. 纵深防御：禁止修改受保护敏感文件 + 防路径逃逸 ────
        normalized = rel.replace("\\", "/").lower()
        if any(frag in f"/{normalized}" for frag in FORBIDDEN_WRITE_FRAGMENTS):
            raise ToolError(f"禁止修改受保护文件: {rel}")

        path = self._resolve(rel)  # 解析绝对路径并验证未越出隔离工作区根目录
        if not path.is_file():
            raise ToolError(f"目标文件不存在: {rel}")

        # ── 3. 精确匹配计数与歧义定位提示（给 LLM 可执行的纠错反馈）──
        original = path.read_text(encoding="utf-8", errors="replace")
        count = original.count(old_text)  # 统计 old_text 在原文件中出现的精确次数
        if count == 0:  # 0 次命中：提示模型先 read_file 核对最新源码与缩进，避免盲猜
            raise ToolError(
                f"在 {rel} 中未找到匹配的 old_text，"
                "请先调用 repository.read_file 核对精确文本与缩进"
            )
        if count > 1 and not replace_all:
            # 命中多处且未开启 replace_all：扫描并返回所有命中的起始行号，帮助模型补充前后 1~2 行上下文实现唯一锚定
            match_lines: list[int] = []
            cursor = 0
            while True:
                idx = original.find(old_text, cursor)
                if idx == -1:
                    break
                match_lines.append(original.count("\n", 0, idx) + 1)  # 统计匹配点之前的换行数 +1 得到 1-based 行号
                cursor = idx + len(old_text)  # 推进游标继续向后查找
            raise ToolError(
                f"在 {rel} 中命中了 {count} 处 old_text（起始行号: {match_lines}），"
                "请补充前后文确保唯一匹配，或显式设置 replace_all=true"
            )

        # ── 4. 执行替换、校验体积上限并落盘 ────────────────────
        updated = (
            original.replace(old_text, new_text)  # replace_all=True：全文件替换
            if replace_all
            else original.replace(old_text, new_text, 1)  # 默认仅替换唯一的第 1 处
        )
        if len(updated.encode("utf-8")) > MAX_WRITE_BYTES:  # 防止异常生成超大文件撑爆磁盘
            raise ToolError(f"替换后文件大小超过 {MAX_WRITE_BYTES} 字节上限")

        first_idx = original.find(old_text)  # 计算首个替换点的起始行号，回传给上层审计日志
        start_line = original.count("\n", 0, first_idx) + 1
        path.write_text(updated, encoding="utf-8")  # 以 UTF-8 写回修改后的文件内容

        return {  # 返回结构化变更摘要，帮助模型确认修改位置与行数变化
            "path": self._rel(path),  # 相对工作区的标准路径
            "replacements": count if replace_all else 1,  # 实际替换次数
            "start_line": start_line,  # 首个替换点行号
            "old_lines": old_text.count("\n") + 1,  # 原片段行数
            "new_lines": new_text.count("\n") + 1,  # 新片段行数
            "new_size": path.stat().st_size,  # 修改后文件字节数
        }

    async def _apply_patch(self, args: dict[str, Any]) -> dict[str, Any]:
        """
        用 `git apply` 应用 unified diff。

        为什么用 git apply 而不是自己解析 diff：
        git 已经处理了各种边界（换行符、文件不存在、上下文匹配）。
        仍然走白名单 + 参数数组，补丁内容通过 stdin 传入，不落临时文件。
        """
        patch = str(args.get("patch") or "")  # 获取模型生成的 unified diff 文本
        if not patch.strip():  # 拦截空白补丁
            raise ToolError("patch 不能为空")
        if len(patch.encode("utf-8")) > MAX_WRITE_BYTES:  # 限制补丁体积，防超大输入
            raise ToolError("补丁过大")

        # 纵深防御：逐一解析 unified diff 头中的目标文件路径，
        # 1) 拦截敏感文件（.env / .git/config / .git/hooks / 私钥），防止借补丁绕过 write_file/edit_file 限制；
        # 2) 通过 self._resolve() 做工作区容器检查，防止 `+++ b/../../etc/cron.d/evil` 路径逃逸。
        from repoforge_core.tools.policy import _extract_patch_paths

        for rel_target in _extract_patch_paths(patch):
            normalized = rel_target.replace("\\", "/").lower()
            if any(frag in f"/{normalized}" for frag in FORBIDDEN_WRITE_FRAGMENTS):
                raise ToolError(f"补丁禁止修改受保护文件: {rel_target}")
            self._resolve(rel_target)  # 确认补丁目标严格落在工作区内部

        # 两阶段原子性保障：先做一次 --check dry-run，确认整个补丁能干净应用；失败时不留下改了一半的脏文件
        check = await self._run_git_apply(patch, dry_run=True)
        if check.exit_code != 0:
            raise ToolError(f"补丁无法应用: {check.stderr[:800]}")

        # 干跑校验通过后，再真正落盘应用补丁
        applied = await self._run_git_apply(patch, dry_run=False)
        if applied.exit_code != 0:
            raise ToolError(f"补丁应用失败: {applied.stderr[:800]}")

        return {
            "applied": True,  # 显式标记成功应用
            "dry_run": check.to_dict(),  # 保留干跑结果供审计排查
            "result": applied.to_dict(),  # 保留实际执行输出
        }

    async def _run_git_apply(self, patch: str, dry_run: bool):
        """内部：调用 `git apply`（--check 为干跑模式，通过 stdin 喂入补丁避免临时文件清理难题）。"""
        import asyncio  # 局部导入 asyncio，用于 to_thread 异步桥接同步 subprocess

        # `--whitespace=nowarn` 抑制行尾空白告警噪音，避免大模型误判为失败
        argv = ["git", "apply", "--whitespace=nowarn"]
        if dry_run:  # 干跑模式仅校验上下文与行号是否匹配，不改任何文件
            argv.append("--check")
        argv.append("-")  # `-` 指示 git apply 从标准输入 stdin 读取补丁内容

        runner = self._process_runner()  # 复用 runner 持有的隔离工作区 cwd
        # git apply 需要从 stdin 读补丁，ProcessRunner 不直接支持，
        # 这里用同样的白名单/超时/无 shell 规则手动执行一次。
        import os
        import subprocess

        from repoforge_core.tools.sandbox import ProcessOutcome, _decode, _truncate

        # 极简环境变量白名单：只保留定位 git 与临时目录所需的系统变量，杜绝密钥泄露
        env = {
            k: v
            for k, v in os.environ.items()
            if k in {"PATH", "HOME", "SYSTEMROOT", "TEMP", "TMP"}
        }
        try:
            # 卸载到线程池运行阻塞式 subprocess.run，确保不卡死主事件循环且兼容 Windows
            completed = await asyncio.to_thread(
                subprocess.run,
                argv,  # 固定参数数组 ["git", "apply", ...]
                cwd=str(runner.cwd),  # 锚定在工作区根目录内执行
                env=env,  # 最小化环境变量集合
                input=patch.encode("utf-8"),  # 通过内存管道喂给 stdin，不落临时文件
                capture_output=True,  # 捕获标准输出与标准错误
                timeout=60,  # 60 秒超时保护
                check=False,  # 自行检查 returncode，不直接抛 CalledProcessError
                shell=False,  # 严禁开启 shell，彻底防注入
            )
        except subprocess.TimeoutExpired:  # 超时收敛为 ProcessOutcome 结构，统一由上层判断
            return ProcessOutcome(
                exit_code=-1, stdout="", stderr="git apply 超时", duration_ms=60000, timed_out=True
            )

        # 复用 sandbox 的统一容错解码与头尾截断函数，包装成标准 ProcessOutcome
        return ProcessOutcome(
            exit_code=completed.returncode,
            stdout=_truncate(_decode(completed.stdout), 4000),
            stderr=_truncate(_decode(completed.stderr), 4000),
            duration_ms=0,
        )

    async def _list_changes(self, args: dict[str, Any]) -> dict[str, Any]:
        """列出工作区里的变更文件（基于 `git status --porcelain` 稳定的机器可读格式）。"""
        # `--porcelain` 输出跨 Git 版本稳定的短状态码（如 ` M src/a.py` / `?? new.py`），不受本地语言/颜色配置影响
        outcome = await self._process_runner().run(
            ["git", "status", "--porcelain"], timeout_seconds=30
        )
        # 退出码非 0 说明这不是一个可用的 git 仓库（或 git 不可用），
        # 这属于"工具没干成"，要让模型知道，而不是返回一个空变更列表骗它。
        if outcome.exit_code != 0:
            raise ToolError(
                f"git status 执行失败（exit={outcome.exit_code}）：{outcome.stderr[:400]}"
            )
        changed: list[dict[str, str]] = []  # 收集结构化变更列表
        for line in outcome.stdout.splitlines():
            if len(line) < 4:  # porcelain 格式固定前 2 位状态码 + 第 3 位空格 + 第 4 位起路径，不足 4 字符直接跳过
                continue
            # 切分前两位状态码（暂存区/工作区状态）与路径字段
            changed.append({"status": line[:2].strip(), "path": line[3:].strip()})
        return {"count": len(changed), "changes": changed}

    async def _run_tests(self, args: dict[str, Any]) -> dict[str, Any]:
        """
        跑测试。

        命令来自 `COMMAND_PROFILES` 白名单，不接受模型自带任意命令——
        否则这等于把 shell 交给模型。模型只能选择"用哪个档案 + 测哪些目标"。
        """
        # 1. 从白名单档案表查找对应命令模板，拒绝任意自定义命令
        profile = str(args.get("command_profile") or "pytest")
        template = COMMAND_PROFILES.get(profile)
        if template is None:
            raise ToolError(
                f"未知的命令档案: {profile}，可选: {', '.join(sorted(COMMAND_PROFILES))}"
            )

        # 2. 清洗可选测试目标列表（过滤空串）并封顶超时时间在 600 秒内，防止恶意或误传超大超时卡死 Worker
        targets = [str(t) for t in (args.get("targets") or []) if str(t).strip()]
        timeout_seconds = min(int(args.get("timeout_seconds") or 180), 600)

        argv = list(template)  # 浅拷贝模板列表，避免原地 append/extend 污染全局 COMMAND_PROFILES
        if profile.startswith("pytest"):
            if targets:  # 若模型指定了单个测试文件或用例（如 tests/test_a.py），直接追加实现快速局部验证
                argv.extend(targets)
            else:
                # ⚠️ 这里必须显式传 "."，不能什么都不传。
                #
                # pytest 的 `testpaths` 配置**只在命令行没有路径参数时生效**。
                # 如果工作区恰好被放在某个工程目录内部（比如临时目录建在
                # 本项目下），pytest 会沿着父目录向上找到那个工程的
                # pyproject.toml / pytest.ini，读走它的 `testpaths = ["tests"]`，
                # 于是——它跑去收集**父工程**的测试，而不是工作区里的测试。
                # 结果就是："被测仓库明明没问题，测试却报失败"，
                # 而且会递归地把整个父工程测试套件跑一遍。
                #
                # 传一个显式路径参数（"."）就能让 testpaths 失效，
                # 收集范围回到工作区根目录。
                argv.append(".")

        # 用哪个 Python 解释器跑测试，是个容易踩的坑：
        # COMMAND_PROFILES 里写的是 "python"，交给 PATH 去解析，
        # 但 PATH 上的 python 很可能**不是**这个项目装依赖的那个解释器，
        # 于是出现 "No module named pytest" 这种莫名其妙的全线失败。
        # 这里将模板首位的占位 Python 别名替换为工作区专属 venv 解释器或当前进程解释器
        argv[0] = self._python_for_workspace() if argv[0] in _PYTHON_ALIASES else argv[0]

        # 交由受限 ProcessRunner 执行，并返回包含命令、通过状态、退出码与截断日志的完整摘要
        outcome = await self._process_runner().run(argv, timeout_seconds=timeout_seconds)
        return {
            "profile": profile,  # 所用测试档案名
            "argv": argv,  # 实际执行的完整参数数组，便于问题复现与日志审计
            "passed": outcome.ok,  # 语义化布尔结果（exit_code == 0 且未超时）
            **outcome.to_dict(),  # 展开 exit_code / ok / timed_out / truncated / duration_ms / stdout / stderr
        }


# ═════════════════════════════════════════════════════════════════
# 小工具函数
# ═════════════════════════════════════════════════════════════════

# 写操作工具白名单：当 WorkspaceToolExecutor(read_only=True) 时，命中此集合的调用将被直接拒绝
_WRITE_TOOLS: frozenset[str] = frozenset(
    {"workspace.write_file", "workspace.edit_file", "workspace.apply_patch"}
)

# 命令档案里代表"Python 解释器"的占位写法，实际执行前会被替换成具体路径。
_PYTHON_ALIASES: frozenset[str] = frozenset({"python", "python3", "py"})


def _glob_match(name: str, pattern: str) -> bool:
    """大小写不敏感的通配符匹配（Windows 上文件名本来就不区分大小写，统一转小写保证跨平台一致）。"""
    import fnmatch  # 标准库文件名通配符匹配模块（支持 *、?、[seq]）

    return fnmatch.fnmatch(name.lower(), pattern.lower())


def _is_relative_to(path: Path, base: Path) -> bool:
    """判断 path 是否在 base 目录下（跨平台安全版，避免字符串前缀误判）。"""
    try:
        path.resolve().relative_to(base.resolve())  # 两者均先 resolve 再做层级包含判断
        return True
    except ValueError:  # 不在 base 子树下时 relative_to 抛 ValueError，转为 False
        return False


def _signature_of(node: ast.AST) -> str:
    """从 AST 节点还原出人类可读的签名（利用 Python 3.9+ 内置 ast.unparse 还原类型注解与默认值）。"""
    if isinstance(node, ast.ClassDef):  # 类定义：还原基类列表，如 `class Foo(Bar, Baz)`
        bases = ", ".join(ast.unparse(b) for b in node.bases)
        return f"class {node.name}({bases})" if bases else f"class {node.name}"
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):  # 同步/异步函数与方法定义
        prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
        args = ast.unparse(node.args)  # 完整还原位置参数、关键字参数、类型注解与默认值
        ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""  # 若有返回类型注解则拼接 `-> ReturnType`
        return f"{prefix} {node.name}({args}){ret}"
    return type(node).__name__  # 其他未覆盖 AST 节点的兜底返回


# ═════════════════════════════════════════════════════════════════
# 便捷工厂
# ═════════════════════════════════════════════════════════════════


def create_executor(root: str | Path, read_only: bool = False) -> WorkspaceToolExecutor:
    """创建一个绑定到指定目录的工具执行器（接受 str 或 Path，降低调用方样板代码）。"""
    return WorkspaceToolExecutor(root=Path(root), read_only=read_only)
