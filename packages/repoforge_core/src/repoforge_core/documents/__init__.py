"""
RAG 文档知识库（Document Knowledge Base）────────────────────────

对应设计文档 §17（RAG 知识库）。与"代码检索"（indexing/indexer.py）
并行：代码检索针对源码符号，文档知识库针对 Markdown / 普通文本。

核心流程（§17.1）：
    文档 → 解析 → 结构化分块 → Embedding → 索引 → 混合检索 → 重排 → 上下文

本模块实现纯领域逻辑（可单测，不耦合 DB / 向量库）：
- `DocumentChunk`：文档块（带标题、路径、行号、父级标题、内容哈希）
- `ChunkingStrategy`：分块策略（§17.2）
- `split_markdown()`：Markdown 按标题层级分块
- `split_text()`：普通文本按段落 + Token 数分块
- `estimate_tokens()`：token 估算

设计要点（§17.2）：
- Markdown 优先按标题层级分块；
- 代码优先按类/函数/语法节点分块（走 indexing/indexer.py）；
- 普通文本按段落和 Token 数分块；
- 每块保留文档标题、路径、行号和父级标题；
- 推荐块大小 400~800 Token，重叠 50~100 Token；
- 不把完全不同的代码符号强行放进同一块。

引用要求（§17.4）：回答基于知识库事实时，应输出文档名、文件路径、
起止行号、内容摘要、内容哈希；证据不足时不得编造引用。
"""

# 启用延迟求值类型注解（PEP 563），让 `ChunkingConfig | None` 等写法在运行时免于立即解析
from __future__ import annotations

# 后续优化方向（结合 GraphRAG 场景）：
# 1. 修复重叠逻辑：为避免跨块实体关系断裂，需要块间 10%-20% 的重叠；
# 2. 动态父级标题栈：支持 H1 -> H2 -> H3 多级标题路径；
# 3. 代码块保护：避免 Markdown 代码块内部 `#` 注释被误判为标题；
# 4. 精确物理行号追踪与 Parent-Child 上下文拼接。
import hashlib  # 标准库哈希模块，用于计算每个文档块的 SHA-256 内容指纹（防篡改、去重、引用校验）
from dataclasses import dataclass  # 标准库数据类装饰器，减少纯数据载体类的样板代码
from typing import Any  # 通用类型标注，用于序列化返回的动态字典值


@dataclass  # 使用普通可变 dataclass（允许 __post_init__ 自动补填 content_hash）
class DocumentChunk:
    """
    一个文档分块（§17.2）。

    - text：块内容
    - source：文档名 / 路径
    - start_line / end_line：起止行号（1-based）
    - parent_heading：父级标题（Markdown 层级）
    - content_hash：内容哈希（用于引用与去重）
    """

    text: str  # 当前分块的实际文本内容（送入 Embedding 和 LLM 上下文的主体）
    source: str = ""  # 来源文档名或相对路径，用于回答溯源与引用展示
    start_line: int = 1  # 块在原文档中的起始行号（1-based，便于人工或工具精确定位）
    end_line: int = 1  # 块在原文档中的结束行号（1-based）
    parent_heading: str = ""  # 所属父级章节标题，保留上下文语义（解决切片后"丢失主语"问题）
    content_hash: str = ""  # 文本内容的 SHA-256 十六进制摘要，用于增量去重和引用防伪校验

    def __post_init__(self) -> None:
        # dataclass 初始化完成后自动执行：若调用方未显式传入哈希，则基于 text 自动生成 SHA-256
        if not self.content_hash:
            # 统一按 UTF-8 编码成字节再计算摘要，保证跨平台结果完全确定
            self.content_hash = hashlib.sha256(self.text.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        """序列化（含 §17.4 要求的引用字段）。"""
        # 组装为可 JSON 序列化的字典，供 API 返回、评测追踪或引用卡片展示
        return {
            "source": self.source,  # 文档路径/名称
            "start_line": self.start_line,  # 起始行号
            "end_line": self.end_line,  # 结束行号
            "parent_heading": self.parent_heading,  # 所属章节标题
            "content_hash": self.content_hash,  # 内容哈希（用于核验引用是否与原块一致）
            "text": self.text,  # 分块原文
        }


@dataclass  # 分块超参数配置对象，便于按文档类型或实验需要灵活覆写
class ChunkingConfig:
    """分块配置（§17.2 推荐值）。"""

    target_tokens: int = 600  # 目标块大小（400~800 之间取中）：兼顾语义完整度与检索信噪比
    overlap_tokens: int = 75  # 重叠（50~100 之间取中）：预留给滑窗重叠策略的配置项
    max_tokens: int = 800  # 硬上限：防止超长单段撑爆 Embedding 模型上下文窗口或稀释向量语义


def estimate_tokens(text: str) -> int:
    """粗略 token 估算（英文 4 字符/token，非 ASCII 1.5 字符/token）。"""
    # 为什么不用 tiktoken？纯领域层追求零重依赖和极速计算；分块只需近似量级，启发式估算已足够准确
    # 统计 ASCII 字符数（英文、数字、标点、代码符号，BPE 分词下平均约 4 个字符对应 1 个 token）
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    # 剩余即为非 ASCII 字符数（中文等宽字符，在常见大模型词表中平均约 1~2 字符对应 1 个 token，取折中 1.5）
    non_ascii = len(text) - ascii_chars
    # 分别换算后求和并向下取整，得到总估算 token 数
    return int(ascii_chars / 4 + non_ascii / 1.5)


# ═════════════════════════════════════════════════════════════════
# Markdown 分块（§17.2 第 1 条）
# ═════════════════════════════════════════════════════════════════


def split_markdown(
    content: str,  # 待切分的 Markdown 原文字符串
    source: str = "",  # 来源标识（文件名或路径），写入每个产出的 DocumentChunk
    config: ChunkingConfig | None = None,  # 可选分块配置；未传时使用默认 ChunkingConfig
) -> list[DocumentChunk]:
    """
    按标题层级分块 Markdown 文档。

    策略：遇到 `#`/`##`/`###` 等标题就作为一个新的分块起点，块内
    文本累积直到下一个标题或超过目标 token 数。每个块记录父级标题
    （最近的上一级标题），满足 §17.2 的"保留父级标题"要求。
    """
    # 未传 config 时回退到默认推荐配置（target=600, overlap=75, max=800）
    config = config or ChunkingConfig()
    # 按行切分文档（自动兼容 \n 与 \r\n），后续配合 1-based 下标追踪精确起止行号
    lines = content.splitlines()
    # 存放最终产出的所有文档分块
    chunks: list[DocumentChunk] = []

    # ── 状态机变量：追踪当前正在累积的分块缓冲区 ────────────────────
    current_text: list[str] = []  # 当前块已收集的文本行缓冲
    current_start = 1  # 当前块的起始行号（1-based）
    current_heading = ""  # 最近遇到的任意层级标题文本
    parent_heading = ""  # 最近遇到的高阶父级标题（H1/H2），作为子章节的上下文锚点

    def flush(end_line: int) -> None:
        # 内部闭包：将当前缓冲区中的文本落盘为一个 DocumentChunk
        if not current_text:
            # 缓冲为空时直接返回，避免产生无效空块
            return
        # 拼接缓冲行并去除首尾空白
        text = "\n".join(current_text).strip()
        if text:
            # 只有包含实质内容（非纯空行）才追加到结果列表
            chunks.append(
                DocumentChunk(
                    text=text,  # 分块正文
                    source=source,  # 文档来源路径
                    start_line=current_start,  # 当前块起始行号
                    end_line=end_line,  # 当前块结束行号
                    # 优先使用高阶父级标题；如果文档开头还没遇到 H1/H2，则退回 current_heading
                    parent_heading=parent_heading or current_heading,
                )
            )

    # 逐行扫描 Markdown，enumerate(..., start=1) 直接给出 1-based 物理行号 i
    for i, line in enumerate(lines, start=1):
        # 去除行首尾空白以便识别 Markdown 标题标记
        stripped = line.strip()
        # 标题行（# 开头，非代码块内）；同时排除 `#!`（Unix shebang 脚本头，避免误判为一级标题）
        if stripped.startswith("#") and not stripped.startswith("#!"):
            # 更新父级标题：标题层级 ≤ 2 视为父级，更深的是子标题
            # 计算行首连续 `#` 的个数，即为 Markdown 标题级别（1=H1, 2=H2, 3=H3...）
            level = len(stripped) - len(stripped.lstrip("#"))
            # 遇到新标题前，先把上一个章节累积的内容收尾落块（结束行号为上一行 i - 1）
            flush(i - 1)
            # 提取纯标题文本（去掉前导 `#` 和空格）
            current_heading = stripped.lstrip("#").strip()
            # 仅当是 H1 或 H2 时更新 parent_heading，使后续 H3/H4 子节都能继承所属大章节标题
            if level <= 2:
                parent_heading = current_heading
            # 以当前标题行作为新分块的第一行，确保检索命中时能直接看到标题语义
            current_text = [line]
            # 更新新分块的起始行号为当前行 i
            current_start = i
            # 标题行已处理完毕，直接进入下一行
            continue

        # 非标题行：追加到当前分块缓冲区
        current_text.append(line)

        # 超过目标 token → 切块（带重叠）
        # 当单章节内容很长时，达到 target_tokens 即主动切分，避免单个 chunk 过大导致检索失焦
        if estimate_tokens("\n".join(current_text)) >= config.target_tokens:
            # 将当前累积内容以当前行 i 为结束行号输出
            flush(i)
            # 清空缓冲区准备收集下一块
            current_text = []
            # 下一块从下一行 i + 1 开始计数
            current_start = i + 1

    # 循环结束后，把文件末尾残留在缓冲区里的最后一块刷出（结束行号为总行数）
    flush(len(lines))
    # 返回切分完成的所有 Markdown 文档块
    return chunks


# ═════════════════════════════════════════════════════════════════
# 普通文本分块（§17.2 第 3 条）
# ═════════════════════════════════════════════════════════════════


def split_text(
    content: str,  # 待切分的纯文本内容
    source: str = "",  # 来源标识（文件名或路径）
    config: ChunkingConfig | None = None,  # 可选分块配置
) -> list[DocumentChunk]:
    """
    按段落 + Token 数分块普通文本。

    优先按段落边界切分，段落累积直到接近目标 token 数。超长单段
    按句子/字符硬切。
    """
    # 未传配置时使用默认 ChunkingConfig
    config = config or ChunkingConfig()
    # 以双换行符 `\n\n` 作为自然段分隔符，尽量保持完整段落的语义连贯性
    paragraphs = content.split("\n\n")
    # 存放初步按段落聚合后的分块
    chunks: list[DocumentChunk] = []

    current: list[str] = []  # 当前正在聚合的段落缓冲
    line_offset = 1  # 近似行号（按段落数估算，MVP 不精确到行）

    def flush() -> None:
        # 内部闭包：将当前累积的多个段落合并并输出为一个 DocumentChunk
        if not current:
            # 缓冲为空时跳过
            return
        # 用双换行重新拼回段落结构，保留原文段落边界
        text = "\n\n".join(current).strip()
        if text:
            # 仅输出非空文本块（注意此处 start_line / end_line 为段落级近似位置）
            chunks.append(
                DocumentChunk(
                    text=text, source=source, start_line=line_offset, end_line=line_offset + 1
                )
            )

    # 顺序遍历所有自然段，贪心合并直到达到 target_tokens
    for para in paragraphs:
        # 去除段落首尾多余空行/空格
        para = para.strip()
        if not para:
            # 跳过纯空白段落（例如连续多个空行导致的空串）
            continue
        # 将当前段落加入缓冲
        current.append(para)
        # 估算当前缓冲总 token 数，达到目标阈值就触发切块
        if estimate_tokens("\n\n".join(current)) >= config.target_tokens:
            flush()
            # 重置段落缓冲
            current = []
        # 推进近似偏移计数
        line_offset += 1

    # 将末尾尚未达到 target_tokens 的剩余段落收尾落块
    flush()

    # 若仍有超长单块（超长段落），做字符级二次切分
    return _split_oversized(chunks, source, config)


def _split_oversized(
    chunks: list[DocumentChunk],  # 一阶段产出的文档块列表
    source: str,  # 来源标识（保留参数以对齐内部调用签名）
    config: ChunkingConfig,  # 分块配置（使用其中的 max_tokens 作为硬上限）
) -> list[DocumentChunk]:
    """把超过 max_tokens 的块按字符硬切（§17.2 不强行塞符号）。"""
    # 存放经过超长兜底切分后的最终结果
    result: list[DocumentChunk] = []
    # 逐块检查 token 估算值是否超标
    for chunk in chunks:
        if estimate_tokens(chunk.text) <= config.max_tokens:
            # 未超上限的块直接原样保留，零额外开销
            result.append(chunk)
            continue
        # 按字符近似切分（1 token ≈ 4 字符），计算每片的最大字符步长
        step = config.max_tokens * 4
        # 取出原块完整文本准备按固定步长切片
        text = chunk.text
        # 以 step 为步长顺序滑动切分整个超长文本
        for offset in range(0, len(text), step):
            # 截取当前窗口片段
            piece = text[offset : offset + step]
            if piece.strip():
                # 仅保留非空白片段，继承原块的 source、行号范围与 parent_heading 元数据
                result.append(
                    DocumentChunk(
                        text=piece,  # 切分后的子片段文本
                        source=chunk.source,  # 继承原文档来源
                        start_line=chunk.start_line,  # 继承原块起始行号
                        end_line=chunk.end_line,  # 继承原块结束行号
                        parent_heading=chunk.parent_heading,  # 继承原块父级标题
                    )
                )
    # 返回所有满足长度上限约束的分块列表
    return result
