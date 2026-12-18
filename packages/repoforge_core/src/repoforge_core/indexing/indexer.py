"""
代码索引器（Indexer）────────────────────────────────────────────

索引器负责把"磁盘上的代码"变成"可检索的结构化数据"：

    仓库文件
       ↓ 遍历 + 过滤（跳过 node_modules / 二进制 / 超大文件）
    文件记录（files 表：路径、语言、sha256、大小）
       ↓ 解析
    符号（symbols 表：函数、类、方法，带签名与行号范围）
       ↓ 切块
    检索块（code_chunks 表：源码文本 + 可选向量）
       ↓ 关系
    符号边（symbol_edges 表：定义 / 导入关系）

设计取舍（为什么要读一遍源码，而不是只存行号）：

- **存源码文本**：检索命中后可以直接把代码喂给模型，不必再读磁盘；
- **行号范围**：Agent 需要精确引用时能用 `read_file` 复核；
- **sha256**：判断文件是否变化，支持增量索引（同 hash 跳过）；
- **parser_version**：解析器升级后，旧索引标记为过期，重新索引。

Tree-sitter 说明：
- Python 用标准库 `ast`（零依赖、能拿 docstring/签名，最精确）；
- 其它语言（TS/JS/Go/Rust/Java 等）用 Tree-sitter 提取 class/function/method/import
  符号（见 `_tree_sitter.py`），失败时回退行窗口切块。
"""

# 启用延迟类型求值（PEP 563），让现代联合类型注解在运行时开销最小化
from __future__ import annotations

import ast  # Python 标准库抽象语法树解析器，用于零依赖精确解析 .py 源码
import hashlib  # 标准库摘要算法模块，用于计算文件内容的 SHA-256 指纹
import json  # 标准库 JSON 编解码器，用于序列化 Symbol.span 的起止行号区间
import os  # 提供 os.walk 递归遍历目录树，并支持原地剪枝跳过忽略目录
import subprocess  # 用于调用 `git rev-parse HEAD` 读取仓库当前 commit SHA
from dataclasses import dataclass, field  # 数据类工具，用于定义索引统计载体 IndexStats
from datetime import UTC, datetime  # 使用带时区的 UTC 时间戳记录索引完成时间，避免跨时区歧义
from pathlib import Path  # 面向对象路径操作，统一处理跨平台相对路径与 POSIX 分隔符
from typing import Any  # 用于标注可选的 SQLAlchemy AsyncSession 与外部 embedding 模型对象
from uuid import UUID  # 符号节点主键类型标注

# 引入仓库子域的 ORM 持久化模型与枚举（文件、版本快照、符号、代码块、符号边）
from repoforge_core.repositories.domain.models import (
    CodeChunk,
    EdgeType,
    File,
    Repository,
    RepositoryRevision,
    RepositoryStatus,
    Symbol,
    SymbolEdge,
    SymbolKind,
)

# UUIDv7 生成器：按时间戳单调递增，比随机 UUIDv4 对数据库 B-Tree 主键索引更友好（减少页分裂）
from repoforge_core.shared.infrastructure.orm_base import new_uuid7

# ── 索引参数 ──────────────────────────────────────────────────────

# 当前解析器版本号：当 AST/Tree-sitter 抽取策略升级时递增此值，触发旧 Revision 重建索引
PARSER_VERSION = "ast-v1"
# 向量维度默认值（对齐主流 OpenAI text-embedding-3-small 等 1536 维向量配置，写入 Revision 元数据）
EMBEDDING_DIM = 1536

# 遍历仓库时直接剪枝跳过的噪声目录集合（第三方依赖、构建产物、虚拟环境、缓存、VCS 元数据）
# 使用 frozenset 保证不可变且成员查找为 O(1)
SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",  # Git 版本库元数据目录
        ".hg",  # Mercurial 版本库目录
        ".svn",  # Subversion 版本库目录
        "node_modules",  # Node.js 第三方依赖目录（文件极多且非业务代码）
        ".venv",  # Python 常见本地虚拟环境
        "venv",  # Python 虚拟环境
        "env",  # Python 虚拟环境
        "__pycache__",  # Python 字节码缓存目录
        ".mypy_cache",  # mypy 类型检查缓存
        ".ruff_cache",  # ruff lint 缓存
        ".pytest_cache",  # pytest 运行缓存
        "dist",  # 前端/Python 打包分发产物目录
        "build",  # 编译构建输出目录
        ".next",  # Next.js 构建缓存
        "target",  # Rust/Java Maven 构建产物目录
        "coverage",  # 测试覆盖率报告目录
        ".idea",  # JetBrains IDE 配置目录
        ".vscode",  # VS Code 配置目录
        "site-packages",  # Python 第三方安装目录
        ".pnpm-store",  # pnpm 全局/局部依赖存储
        "vendor",  # Go/PHP 等依赖 vendor 目录
    }
)

# 文件后缀（小写）→ 标准化语言标识映射表；不在表内的后缀会被索引器自动跳过
LANGUAGE_BY_SUFFIX: dict[str, str] = {
    ".py": "python",  # Python（走标准库 ast 精确解析）
    ".ts": "typescript",  # TypeScript（走 Tree-sitter）
    ".tsx": "typescript",  # TypeScript + JSX
    ".js": "javascript",  # JavaScript
    ".jsx": "javascript",  # JavaScript + JSX
    ".go": "go",  # Go
    ".rs": "rust",  # Rust
    ".java": "java",  # Java
    ".rb": "ruby",  # Ruby
    ".php": "php",  # PHP
    ".c": "c",  # C 源文件
    ".h": "c",  # C 头文件
    ".cpp": "cpp",  # C++ 源文件
    ".hpp": "cpp",  # C++ 头文件
    ".cs": "csharp",  # C#（在 _tree_sitter.py 中映射为 c_sharp）
    ".kt": "kotlin",  # Kotlin
    ".swift": "swift",  # Swift
    ".md": "markdown",  # Markdown 文档（走 _index_windowed 行窗口兜底）
    ".sql": "sql",  # SQL 脚本
    ".yaml": "yaml",  # YAML 配置
    ".yml": "yaml",  # YAML 配置
    ".toml": "toml",  # TOML 配置
    ".json": "json",  # JSON 配置
}

MAX_FILE_BYTES = 512 * 1024  # 超过 512KB 的文件不入索引（避免压缩 bundle、超大快照 JSON 拖慢索引与污染检索）
MAX_CHUNK_LINES = 80  # 单个 chunk 最多多少行（控制单块 token 体积，防止巨型类/文件撑爆上下文）
WINDOW_OVERLAP = 10  # 行窗口重叠，避免函数被切断（相邻窗口重叠 10 行，保留跨边界上下文）


@dataclass  # 可变统计对象，在索引流水线执行过程中逐步累加各项指标
class IndexStats:
    """一次索引的统计结果（用于写事件、日志和测试断言）。"""

    files: int = 0  # 成功入库的源文件总数
    symbols: int = 0  # 提取出的符号总数（含模块、类、函数、方法）
    chunks: int = 0  # 生成的可检索代码块总数
    edges: int = 0  # 生成的符号关系边总数（DEFINES + IMPORTS）
    skipped_binary: int = 0  # 因检测到 NUL 字节而被跳过的二进制文件数
    skipped_large: int = 0  # 因超过 MAX_FILE_BYTES 而被跳过的大文件数
    skipped_sensitive: int = 0  # 因命中敏感凭证/密钥路径规则而被跳过的文件数（防止密钥原文入索引）
    languages: dict[str, int] = field(default_factory=dict)  # 各语言文件数分布（用于判定仓库主语言）
    commit_sha: str = ""  # 本次索引对应的 Git HEAD commit SHA（非 Git 目录为 "local"）
    revision_id: str = ""  # 本次索引新建的 RepositoryRevision 主键字符串

    def to_dict(self) -> dict[str, Any]:
        # 转换为纯字典结构，便于写入可观测事件、API 响应或结构化日志
        return {
            "files": self.files,
            "symbols": self.symbols,
            "chunks": self.chunks,
            "edges": self.edges,
            "skipped_binary": self.skipped_binary,
            "skipped_large": self.skipped_large,
            "skipped_sensitive": self.skipped_sensitive,
            "languages": self.languages,
            "commit_sha": self.commit_sha,
            "revision_id": self.revision_id,
        }


# ═════════════════════════════════════════════════════════════════
# 索引器
# ═════════════════════════════════════════════════════════════════


class RepositoryIndexer:
    """
    把一个本地仓库索引进数据库。

    用法:
        indexer = RepositoryIndexer(session, embedding_model=None)
        stats = await indexer.index(repository)      # repository 已从 DB 取出
        print(stats.to_dict())
    """

    def __init__(
        self,
        session: Any,  # SQLAlchemy AsyncSession（调用方控制外部事务 commit/rollback）
        embedding_model: Any = None,  # 可选嵌入模型；为 None 时跳过向量计算，退化为纯词汇+符号检索
        parser_version: str = PARSER_VERSION,  # 解析器版本标记，写入 Revision 便于未来感知过期索引
    ):
        self._session = session  # 保存数据库异步会话引用
        self._embedding_model = embedding_model  # 保存可选嵌入模型引用
        self._parser_version = parser_version  # 保存解析器版本标识

    async def index(self, repository: Repository) -> IndexStats:
        """执行一次完整索引（每次产生新的 Revision）。"""
        # 为什么采用"新建 Revision 快照 + 完成后切换 active_revision_id"模式？
        # 这是经典的 Copy-on-Write / 原子版本切换设计：索引中途失败不会破坏线上正在服务的旧版本检索！
        stats = IndexStats()
        # 解析本地仓库根目录路径并校验其存在性
        root = Path(repository.source_path)
        if not root.is_dir():
            raise FileNotFoundError(f"仓库路径不存在: {root}")

        # 读取当前 Git HEAD 提交哈希（非 Git 仓库安全降级为 "local"）
        stats.commit_sha = _git_commit_sha(root)
        # 将仓库状态切换为 INDEXING 并立即 flush，让外部监控/前端能及时看到"索引中"状态
        repository.status = RepositoryStatus.INDEXING
        await self._session.flush()

        # 创建一个全新的不可变版本快照记录（RepositoryRevision）
        revision = RepositoryRevision(
            id=new_uuid7(),  # 有序 UUIDv7 主键
            repository_id=repository.id,  # 归属仓库外键
            commit_sha=stats.commit_sha,  # 对应的代码版本提交号
            parser_version=self._parser_version,  # 记录解析器版本，便于后续灰度或强制重索引
            embedding_model=_embedding_model_name(self._embedding_model),  # 记录嵌入模型名称，防止不同模型向量混搜
            embedding_dim=EMBEDDING_DIM,  # 记录向量维度元信息
        )
        self._session.add(revision)
        # 必须先 flush 落入当前事务，确保 revision.id 满足后续 File/Symbol/CodeChunk 的外键约束
        await self._session.flush()
        stats.revision_id = str(revision.id)

        # ── 遍历文件 ────────────────────────────────────────
        for path in _iter_source_files(root):
            # 根据小写扩展名映射语言；未知后缀直接忽略（如图片、锁文件、临时产物等）
            language = LANGUAGE_BY_SUFFIX.get(path.suffix.lower())
            if language is None:
                continue

            # 统一使用 POSIX 正斜杠相对路径，消除 Windows `\` 与 Linux `/` 的跨平台差异
            rel_path = path.relative_to(root).as_posix()
            # 安全防线：跳过敏感凭证/密钥文件（如 credentials.json / secrets.yaml / .env.*），
            # 防止把仓库里的明文密钥索引进 code_chunks 表并在后续代码检索中泄露给模型
            if _is_sensitive_path(rel_path):
                stats.skipped_sensitive += 1
                continue

            try:
                # 先以原始字节方式读取：既能准确判断大小和 NUL 字节，也能喂给 Tree-sitter 与 SHA-256
                raw = path.read_bytes()
            except OSError:
                # 遇到权限不足、断链符号链接或文件被并发删除时跳过，不中断整仓索引
                continue
            if len(raw) > MAX_FILE_BYTES:
                # 跳过超大文件（如打包压缩 JS），记录统计便于排查遗漏
                stats.skipped_large += 1
                continue
            if _looks_binary(raw):
                # 跳过含 NUL 字节的伪装二进制文件，防止写入脏文本到数据库
                stats.skipped_binary += 1
                continue

            # 用 UTF-8 容错解码成文本（非标准编码字符替换为 U+FFFD，避免 UnicodeDecodeError 崩掉全仓）
            text = raw.decode("utf-8", errors="replace")
            # 计算文件原始字节的 SHA-256 哈希，为增量索引比对与内容溯源提供指纹
            digest = hashlib.sha256(raw).hexdigest()

            # 写入 File 元数据记录
            self._session.add(
                File(
                    id=new_uuid7(),  # 文件记录主键
                    revision_id=revision.id,  # 绑定到本次 Revision
                    path=rel_path,  # 仓库内相对路径
                    language=language,  # 识别出的编程语言
                    content_hash=digest,  # SHA-256 内容指纹
                    size=len(raw),  # 文件字节大小
                    is_binary=False,  # 已通过二进制检测，标记为文本文件
                )
            )
            stats.files += 1
            # 累加该语言的文件计数，收尾时用于统计仓库的主导语言
            stats.languages[language] = stats.languages.get(language, 0) + 1

            # 按语言分派解析策略：
            # - Python 走标准库 AST 精确符号切块
            # - Markdown 走 `documents.split_markdown` 按标题层级语义切块（保留父标题上下文）
            # - 其它编程语言走 Tree-sitter（失败自动回退行窗口）
            if language == "python":
                produced = await self._index_python(revision, rel_path, text)
            elif language == "markdown":
                produced = await self._index_markdown(revision, rel_path, text)
            else:
                produced = await self._index_non_python(revision, rel_path, text, language, raw)

            # 累加单文件产出的 (符号数, 代码块数, 关系边数)
            stats.symbols += produced[0]
            stats.chunks += produced[1]
            stats.edges += produced[2]

            # 每 50 个文件刷一次，避免一个巨大事务把内存吃满（分批 flush 释放 ORM identity map 积压的待插入对象）
            if stats.files % 50 == 0:
                await self._session.flush()

        # ── 收尾 ────────────────────────────────────────────
        # 回写本次 Revision 的汇总计数与索引完成时间
        revision.file_count = stats.files
        revision.symbol_count = stats.symbols
        revision.chunk_count = stats.chunks
        revision.indexed_at = datetime.now(UTC)
        # 原子切换仓库状态与生效版本指针，检索侧从此开始命中新版本
        repository.status = RepositoryStatus.INDEXED
        repository.active_revision_id = revision.id
        # 根据文件数占比最高的语言更新仓库主语言标签
        repository.language = _dominant_language(stats.languages)
        await self._session.flush()
        return stats

    # ── Python：AST 精确解析 ────────────────────────────────

    async def _index_python(
        self, revision: RepositoryRevision, rel_path: str, text: str
    ) -> tuple[int, int, int]:
        """
        用标准库 ast 解析 Python 文件。

        产出:
        - 每个 class/function/method 一个 Symbol（带签名、docstring、行号）
        - 每个有函数体的节点一个 chunk（把源码本身作为检索单元）
        - 一条 "模块 defines 符号" 的边，以及 import 关系的边
        """
        try:
            # 使用 Python 内置编译器前端解析源码为 AST
            tree = ast.parse(text)
        except SyntaxError:
            # 语法错误的文件（例如模板片段、Python 2 遗留脚本）退化为行窗口，确保依然可被检索
            produced = await self._index_windowed(revision, rel_path, text, "python")
            return produced

        # 预先按行切分，后续通过 AST 节点的 1-based 行号快速截取函数/类源码
        lines = text.splitlines()
        # 将相对路径 `pkg/foo/bar.py` 规范化为点分模块名 `pkg.foo.bar`
        module_name = Path(rel_path).with_suffix("").as_posix().replace("/", ".")
        # 先为当前文件本身创建一个 MODULE 级 Symbol，作为 DEFINES 与 IMPORTS 关系的源节点
        module_symbol_id = new_uuid7()
        self._session.add(
            Symbol(
                id=module_symbol_id,
                revision_id=revision.id,
                file_path=rel_path,
                kind=SymbolKind.MODULE,  # 模块节点类型
                name=Path(rel_path).name,  # 简短文件名（如 indexer.py）
                qualified_name=module_name,  # 完整点分限定名
                span=json.dumps({"start_line": 1, "end_line": max(len(lines), 1)}),  # 覆盖整份文件行号
                signature=None,  # 模块没有函数签名
                docstring=(ast.get_docstring(tree) or "")[:2000] or None,  # 抽取模块级文档字符串并截断防过长
            )
        )
        # 已创建 1 个模块符号，初始化计数三元组
        symbol_count, chunk_count, edge_count = 1, 0, 0

        # 遍历顶层类、函数以及类的直接方法
        for node in _walk_top_level(tree):
            # 过滤没有 name 属性的普通顶层语句（如赋值、表达式、import 等）
            name = getattr(node, "name", None)
            if not name:
                continue

            # 区分 CLASS 与 FUNCTION（类方法此处归类为 FUNCTION，便于统一检索）
            kind = SymbolKind.CLASS if isinstance(node, ast.ClassDef) else SymbolKind.FUNCTION
            # 生成限定名（module.symbol）
            qualifier = _qualify(node, module_name)
            # 利用 ast.unparse 精确还原函数参数、返回类型注解或类继承列表
            signature = _signature(node)
            # 提取符号自身的 docstring（帮助语义与符号检索理解其意图）
            docstring = ast.get_docstring(node) or ""
            # 1-based 起始与结束行号（end_lineno 缺失时回退为 start）
            start = node.lineno
            end = getattr(node, "end_lineno", start) or start

            # 持久化当前符号记录
            symbol_id = new_uuid7()
            self._session.add(
                Symbol(
                    id=symbol_id,
                    revision_id=revision.id,
                    file_path=rel_path,
                    kind=kind,
                    name=name,
                    qualified_name=qualifier,
                    span=json.dumps({"start_line": start, "end_line": end}),
                    signature=signature,
                    docstring=docstring[:2000] or None,  # 限制最大 2000 字符防止大段注释膨胀表空间
                )
            )
            symbol_count += 1

            # chunk = 符号的源码（超过上限就截断，避免一个巨型类吃掉上下文）
            # 注意 Python 切片是 0-based 左闭右开，因此 1-based 的 [start, end] 对应 lines[start - 1 : end]
            body = "\n".join(lines[start - 1 : min(end, start + MAX_CHUNK_LINES - 1)])
            chunk = CodeChunk(
                id=new_uuid7(),
                revision_id=revision.id,
                file_path=rel_path,
                symbol_id=symbol_id,  # 关联所属符号，方便符号检索直接带回实现体
                chunk_type="class_definition" if kind is SymbolKind.CLASS else "function_body",
                text=body,
                token_count=len(body) // 4,  # 粗略估算代码 token 数（约 4 字符 / token）
                start_line=start,
                end_line=min(end, start + MAX_CHUNK_LINES - 1),
            )
            # 若注入了嵌入模型，则为该代码块计算并附加向量
            await self._attach_embedding(chunk)
            self._session.add(chunk)
            chunk_count += 1

            # 边：模块 → 定义该符号（用于后续构建代码知识图谱与结构导航）
            self._session.add(
                SymbolEdge(
                    id=new_uuid7(),
                    revision_id=revision.id,
                    source_symbol_id=module_symbol_id,  # 起点：当前模块
                    target_key=qualifier,  # 终点：被定义符号的限定名
                    edge_type=EdgeType.DEFINES,  # 关系类型：定义
                )
            )
            edge_count += 1

        # import 关系（遍历 AST 收集模块依赖边，支撑跨文件影响分析与 GraphRAG 代码图构建）
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                # 处理 `import a, b as c` 形式：每个导入别名写一条 IMPORTS 边
                for alias in node.names:
                    edge_count += self._add_import_edge(revision, module_symbol_id, alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                # 处理 `from pkg.mod import x` 形式：指向被导入的模块名（跳过纯相对空 module 如 `from . import x`）
                edge_count += self._add_import_edge(revision, module_symbol_id, node.module)

        return symbol_count, chunk_count, edge_count

    def _add_import_edge(self, revision: RepositoryRevision, source_id: UUID, target: str) -> int:
        # 辅助方法：封装创建一条 IMPORTS 类型的 SymbolEdge，减少重复样板代码并返回增量 1
        self._session.add(
            SymbolEdge(
                id=new_uuid7(),
                revision_id=revision.id,
                source_symbol_id=source_id,  # 导入发起方（通常是当前模块）
                target_key=target,  # 被导入的目标模块名/路径
                edge_type=EdgeType.IMPORTS,  # 关系类型：导入依赖
            )
        )
        return 1

    # ── 非 Python：Tree-sitter 提取符号（回退行窗口）──────

    async def _index_non_python(
        self,
        revision: RepositoryRevision,
        rel_path: str,
        text: str,
        language: str,
        raw: bytes,
    ) -> tuple[int, int, int]:
        """
        对非 Python 语言，先用 Tree-sitter 提取符号；失败则回退行窗口。

        设计取舍：
        Tree-sitter 能跨语言提取 class/function/method/import，让 TS/Go/Rust 等
        语言也能有符号级索引；但语法错误、语言不支持时要回退行窗口，
        保证"任何文件都能入索引"，而不是整份丢弃。
        """
        # 局部导入 Tree-sitter 封装模块，保持按需加载与低耦合
        from repoforge_core.indexing._tree_sitter import extract_symbols

        # 传入原始 bytes 调用 Tree-sitter 提取符号和导入列表
        extracted = extract_symbols(language, raw)
        if extracted is None or not extracted.symbols:
            # 提不出符号（不支持如 markdown/yaml/json 或存在严重语法错误）→ 行窗口兜底
            return await self._index_windowed(revision, rel_path, text, language)

        # 按行切分文本用于截取每个符号的代码体
        lines = text.splitlines()
        # 构造与 Python 风格一致的点分模块名
        module_name = Path(rel_path).with_suffix("").as_posix().replace("/", ".")
        # 先创建当前文件的 MODULE 级父符号
        module_symbol_id = new_uuid7()
        self._session.add(
            Symbol(
                id=module_symbol_id,
                revision_id=revision.id,
                file_path=rel_path,
                kind=SymbolKind.MODULE,
                name=Path(rel_path).name,
                qualified_name=module_name,
                span=json.dumps({"start_line": 1, "end_line": max(len(lines), 1)}),
                signature=None,
                docstring=None,  # Tree-sitter 跨语言统一提取暂不解析各异的注释/docstring 格式
            )
        )
        symbol_count, chunk_count, edge_count = 1, 0, 0

        # 遍历 Tree-sitter 提取出的每个类/函数/方法符号
        for sym in extracted.symbols:
            # 映射到领域枚举（method 与 function 统一映射为 SymbolKind.FUNCTION）
            kind = SymbolKind.CLASS if sym.kind == "class" else SymbolKind.FUNCTION
            qualifier = f"{module_name}.{sym.name}"
            symbol_id = new_uuid7()
            self._session.add(
                Symbol(
                    id=symbol_id,
                    revision_id=revision.id,
                    file_path=rel_path,
                    kind=kind,
                    name=sym.name,
                    qualified_name=qualifier,
                    span=json.dumps({"start_line": sym.start_line, "end_line": sym.end_line}),
                    signature=sym.signature,  # 使用 Tree-sitter 截取的首行签名
                    docstring=None,
                )
            )
            symbol_count += 1

            # 计算 0-based 切片范围，并同样受 MAX_CHUNK_LINES 截断保护
            start = max(sym.start_line - 1, 0)
            end = min(sym.end_line, start + MAX_CHUNK_LINES)
            body = "\n".join(lines[start:end])
            # 生成与该符号绑定的 CodeChunk
            chunk = CodeChunk(
                id=new_uuid7(),
                revision_id=revision.id,
                file_path=rel_path,
                symbol_id=symbol_id,
                chunk_type="class_definition" if sym.kind == "class" else "function_body",
                text=body,
                token_count=len(body) // 4,
                start_line=sym.start_line,
                end_line=end,
            )
            # 附加可选语义向量
            await self._attach_embedding(chunk)
            self._session.add(chunk)
            chunk_count += 1

            # 建立 模块 --DEFINES--> 符号 边
            self._session.add(
                SymbolEdge(
                    id=new_uuid7(),
                    revision_id=revision.id,
                    source_symbol_id=module_symbol_id,
                    target_key=qualifier,
                    edge_type=EdgeType.DEFINES,
                )
            )
            edge_count += 1

        # 将 Tree-sitter 提取出的外部导入目标全部转为 IMPORTS 关系边
        for target in extracted.imports:
            edge_count += self._add_import_edge(revision, module_symbol_id, target)

        return symbol_count, chunk_count, edge_count

    # ── Markdown：按标题层级语义切块（复用 documents.split_markdown）──

    async def _index_markdown(
        self, revision: RepositoryRevision, rel_path: str, text: str
    ) -> tuple[int, int, int]:
        """
        对 Markdown 文档调用 `documents.split_markdown()` 按标题层级切块。

        相比机械行窗口切块：
        1. 每个章节完整落在一个 Chunk 内，不会把一段架构说明生硬截断；
        2. 为子章节保留父级标题（`parent_heading`），检索命中子节时模型依然知道它隶属于哪个大章节。
        """
        from repoforge_core.documents import estimate_tokens, split_markdown

        doc_chunks = split_markdown(text, source=rel_path)
        if not doc_chunks:  # 纯空 Markdown 跳过
            return (0, 0, 0)

        chunks = 0
        for dc in doc_chunks:
            # 若存在父级标题且尚未出现在正文首行，则拼入上下文前缀增强检索召回与阅读理解
            body = (
                f"[{dc.parent_heading}]\n{dc.text}"
                if dc.parent_heading and not dc.text.startswith(f"# {dc.parent_heading}")
                else dc.text
            )
            chunk = CodeChunk(
                id=new_uuid7(),
                revision_id=revision.id,
                file_path=rel_path,
                symbol_id=None,
                chunk_type="markdown_section",  # 标识来自 Markdown 标题语义切块
                text=body,
                token_count=estimate_tokens(body),
                start_line=dc.start_line,
                end_line=dc.end_line,
            )
            await self._attach_embedding(chunk)
            self._session.add(chunk)
            chunks += 1
        return (0, chunks, 0)

    # ── 其它语言：行窗口 ───────────────────────────────────

    async def _index_windowed(
        self, revision: RepositoryRevision, rel_path: str, text: str, language: str
    ) -> tuple[int, int, int]:
        """
        把文件按固定行窗口切块。

        为什么不用固定字符数？
        行窗口能保证 chunk 边界尽量落在行首，模型读起来更自然，
        行号引用也仍然有效。
        """
        lines = text.splitlines()
        # 空文件不产生任何块，直接返回全零统计
        if not lines:
            return (0, 0, 0)

        chunks = 0
        start = 0  # 当前滑动窗口起始行下标（0-based）
        while start < len(lines):
            # 计算窗口结束位置（0-based 右开边界，同时也等于 1-based 结束行号）
            end = min(start + MAX_CHUNK_LINES, len(lines))
            body = "\n".join(lines[start:end])
            # 跳过纯空行窗口，避免往检索库塞入无信息噪声
            if body.strip():
                chunk = CodeChunk(
                    id=new_uuid7(),
                    revision_id=revision.id,
                    file_path=rel_path,
                    symbol_id=None,  # 行窗口切块没有对应的具体语法符号
                    chunk_type=f"{language}_window",  # 标记块来源，便于排错与分析
                    text=body,
                    token_count=len(body) // 4,
                    start_line=start + 1,  # 转换为 1-based 起始行号
                    end_line=end,
                )
                await self._attach_embedding(chunk)
                self._session.add(chunk)
                chunks += 1
            # 已滑到文件最后一行，退出循环防止重叠回退引起死循环
            if end >= len(lines):
                break
            # 滑动窗口前进：回退 WINDOW_OVERLAP 行以保留上下文重叠；若窗口过短则强制前进到 end 防死循环
            start = end - WINDOW_OVERLAP if end - WINDOW_OVERLAP > start else end
        # 行窗口模式只产出 chunk，不产出 Symbol 和 SymbolEdge
        return (0, chunks, 0)

    # ── 向量 ────────────────────────────────────────────────

    async def _attach_embedding(self, chunk: CodeChunk) -> None:
        """
        如果配置了 embedding 模型，给 chunk 算向量。

        没有模型时留空——检索会自动跳过向量这一路，
        不会报错，也不会污染数据。
        """
        # 未配置嵌入模型时零开销直接返回（支持离线 / 纯关键词检索部署模式）
        if self._embedding_model is None:
            return
        try:
            # 局部导入模型调用适配层，避免索引器强绑定模型供应商 SDK
            from repoforge_core.agents.model_provider import embed_one

            # 截断前 4000 字符做向量编码，防止极端超长代码行超过 Embedding 接口最大输入限制
            vector = await embed_one(self._embedding_model, chunk.text[:4000])
        except Exception:  # noqa: BLE001 - 嵌入失败不应该中断整个索引
            # 网络抖动、限流或模型异常时优雅降级，确保其余词汇与符号索引仍可完整入库
            return
        if vector:
            # 将返回的浮点向量列表挂载到 ORM 对象上（pgvector 列）
            chunk.embedding = vector


# ═════════════════════════════════════════════════════════════════
# 辅助函数
# ═════════════════════════════════════════════════════════════════


def _iter_source_files(root: Path):
    """遍历仓库中的候选文件（跳过噪声目录）。"""
    # 使用生成器惰性产出 Path，节省大型仓库的内存占用
    for dirpath, dirnames, filenames in os.walk(root):
        # 关键技巧：使用切片赋值 `dirnames[:] = ...` 原地修改 os.walk 的子目录列表，
        # 让 os.walk 根本不会进入 SKIP_DIRS 和以 `.` 开头的隐藏目录（剪枝，而非进去了再过滤）
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            # 跳过隐藏文件（如 .env、.DS_Store，顺便降低把本地密钥误入索引的风险）
            if name.startswith("."):
                continue
            yield Path(dirpath) / name


def _looks_binary(raw: bytes) -> bool:
    """用 NUL 字节判断二进制（Git 也是这么做的）。"""
    # 只检查文件前 8KB（8192 字节）中是否包含 `\x00`：文本源码几乎不含 NUL，而二进制格式头部普遍存在，速度极快
    return b"\x00" in raw[:8192]


# 索引阶段需要额外拦截的敏感配置文件名特征（与 PolicyEngine 敏感路径规则互补）
_SENSITIVE_INDEX_FRAGMENTS: tuple[str, ...] = (
    "credentials",  # 如 credentials.json / aws_credentials.yaml
    "secrets.",  # 如 secrets.yaml / secrets.json / secrets.toml
    "/secrets/",  # 独立密钥目录
    "id_rsa",  # SSH 私钥
    "id_ed25519",  # SSH 私钥
    ".env",  # 任意 .env / .env.json 变体
)


def _is_sensitive_path(rel_path: str) -> bool:
    """
    判断相对路径是否属于敏感凭证/密钥文件（统一复用 PolicyEngine 规则 + 索引敏感后缀特征）。
    命中时跳过索引，防止明文密钥进入数据库全文索引与向量库。
    """
    from repoforge_core.tools.policy import PolicyEngine

    if PolicyEngine._has_forbidden_target({"path": rel_path}):
        return True
    lowered = f"/{rel_path.replace('\\', '/').lower()}"
    return any(frag in lowered for frag in _SENSITIVE_INDEX_FRAGMENTS)


def _git_commit_sha(root: Path) -> str:
    """
    读取当前 HEAD 的 commit sha。

    不是 Git 仓库时返回 "local"——仍然允许索引普通目录，
    只是无法做"代码版本"级别的追踪。
    """
    try:
        # 使用列表参数 + shell=False 避免命令注入风险，并设置 10s 超时防止挂死
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),  # 在目标仓库目录下执行
            capture_output=True,  # 捕获 stdout/stderr，避免污染主进程输出
            text=True,  # 自动按文本解码输出
            timeout=10,  # 防止异常挂载盘或锁阻塞索引流程
            check=False,  # 非零退出码不抛异常，由下方 returncode 统一处理
            shell=False,  # 禁用 shell 解析，符合安全最佳实践
        )
    except (OSError, subprocess.SubprocessError):
        # 环境未安装 git 或命令超时时安全降级
        return "local"
    if completed.returncode != 0:
        # 目录不是 Git 仓库或尚无任何 commit 时返回 "local"
        return "local"
    # 截取最多 64 字符（标准 SHA-1 为 40 字符，SHA-256 为 64 字符），空输出则回退 "local"
    return completed.stdout.strip()[:64] or "local"


def _walk_top_level(tree: ast.Module):
    """
    顺序遍历顶层定义，并把类的方法也展开。

    这样 `class A: def m()` 会同时产出 A 和 A.m 两个符号，
    检索 "m" 时也能命中。
    """
    # 只遍历模块顶层和类的一级成员，刻意忽略函数内部的嵌套 closure 函数，避免符号表过于噪杂
    for node in tree.body:
        yield node
        if isinstance(node, ast.ClassDef):
            for child in node.body:
                # 同时涵盖同步方法 `def` 和异步方法 `async def`
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield child


def _qualify(node: ast.AST, module_name: str) -> str:
    """生成限定名（模块.类.方法）。嵌套层级简化为一层。"""
    # MVP 简化为 `模块名.符号名`，在同模块内保持轻量直观
    return f"{module_name}.{getattr(node, 'name', '?')}"


def _signature(node: ast.AST) -> str | None:
    """还原函数/类的签名文本。"""
    try:
        if isinstance(node, ast.ClassDef):
            # 还原父类继承列表（如 `class Foo(Bar, Baz)`）
            bases = ", ".join(ast.unparse(b) for b in node.bases)
            return f"class {node.name}({bases})" if bases else f"class {node.name}"
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # 保留 async 关键字、完整参数列表（含类型注解和默认值）以及返回值注解
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
            return f"{prefix} {node.name}({ast.unparse(node.args)}){ret}"
    except Exception:  # noqa: BLE001 - 某些节点 unparse 会失败，忽略即可
        return None
    return None


def _dominant_language(languages: dict[str, int]) -> str:
    # 统计文件数最多的语言作为仓库主语言；空仓库返回 "unknown"
    if not languages:
        return "unknown"
    return max(languages.items(), key=lambda kv: kv[1])[0]


def _embedding_model_name(model: Any) -> str:
    """取嵌入模型的标识名（不同实现的属性名不一样，兼容一下）。"""
    # 未配置模型时记录 "none"
    if model is None:
        return "none"
    # 依次兼容 `.name` 和 `.model_name` 两种常见客户端属性，都没有则回退 "unknown"
    return str(getattr(model, "name", None) or getattr(model, "model_name", "unknown"))
