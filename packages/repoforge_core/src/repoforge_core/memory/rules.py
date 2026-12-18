"""
L2 声明式仓库规则层（Declarative Repository Rules）───────────────

借鉴 Claude Code（CLAUDE.md）、OpenAI Codex（AGENTS.md）与 Google Antigravity
（分层 Rules + 路径触发）的工程实践，将“项目硬规范”与“概率性历史经验检索”解耦：

1. **Always-on 仓库根规则（确定性必加载）**：
   按优先级读取仓库根目录下的 `REPOFORGE.md`、`AGENTS.md`、`CLAUDE.md`。
2. **Path-scoped 渐进式规则（`.repoforge/rules/*.md` / `.claude/rules/*.md`）**：
   支持在文件顶部通过轻量 YAML frontmatter 声明 `globs:`（如 `app/services/*.py`），
   仅在本次任务涉及匹配路径时才按需加载，避免无关规范占用上下文窗口。
3. **优先级与预算边界**：
   L2 声明式硬规则优先级高于 L4 历史经验记忆；同时受单文件与总字符上限保护，
   防止超长文档挤占代码检索上下文。
"""

from __future__ import annotations  # 启用延迟求值类型注解

import fnmatch  # 标准库通配符匹配模块：用于判断文件路径是否命中规则声明的 globs 模式
import re  # 正则表达式库：用于拆分逗号分隔的列表项
from collections.abc import Sequence  # 抽象序列类型注解（兼容 list / tuple）
from dataclasses import dataclass, field  # 数据类装饰器及可变默认字段工厂
from pathlib import Path  # 跨平台路径操作对象
from typing import Any  # 通用 JSON 字典值类型注解

# 仓库根目录常驻声明式规则文件名（按优先级从高到低依次加载，兼容主流 Coding Agent 生态约定）
ROOT_RULE_FILENAMES: tuple[str, ...] = (
    "REPOFORGE.md",  # 本项目原生仓库级规范文件（最高优先级）
    "AGENTS.md",  # OpenAI Codex / 通用 Agent 规范约定
    "CLAUDE.md",  # Anthropic Claude Code 规范约定
)

# 仓库内模块化规则子目录（按优先级从高到低，支持存放多份按路径触发的 .md 规范，也是 /learn 进化落盘目录）
RULE_DIRECTORIES: tuple[str, ...] = (
    ".repoforge/rules",  # 本项目原生规则目录（含自动沉淀的 learned-*.md）
    ".claude/rules",  # 兼容 Claude Code 的规则目录
)


@dataclass(frozen=True)  # 不可变值对象：一条规则加载完成后不允许中途被改写
class LoadedRule:
    """单条已加载的 L2 声明式规则元数据与正文。"""

    source_path: str  # 相对仓库根目录的 POSIX 路径（如 "REPOFORGE.md" 或 ".repoforge/rules/testing.md"）
    scope: str  # 作用域类型："always_on"（始终加载）或 "path_scoped"（按路径 glob 触发）
    content: str  # 裁剪后（在字符预算内）的规则正文
    globs: tuple[str, ...] = ()  # 触发该规则的路径通配符元组（空元组表示 always_on）
    description: str = ""  # 可选的一句话规则说明（来自 frontmatter 的 description 字段）
    truncated: bool = False  # 标记正文是否因超出单文件/总字符预算而被截断（便于审计与前端提示）

    def to_dict(self) -> dict[str, Any]:
        """序列化为可写入 LangGraph State / Postgres Checkpoint 的纯 JSON 字典。"""
        return {
            "source_path": self.source_path,  # 规则来源文件
            "scope": self.scope,  # 生效范围
            "description": self.description,  # 规则简介
            "globs": list(self.globs),  # tuple 转 list 以兼容标准 JSON 序列化
            "content": self.content,  # 规则正文
            "truncated": self.truncated,  # 是否发生截断
        }


@dataclass
class DeclarativeRulesResult:
    """一次仓库规则扫描的完整结果（包含命中的规则与被路径过滤跳过的规则列表）。"""

    rules: list[LoadedRule] = field(default_factory=list)  # 成功加载生效的规则列表
    skipped_unmatched: list[str] = field(default_factory=list)  # 因 globs 不匹配当前任务路径而跳过的规则路径（便于调试/可观测）

    def to_state_list(self) -> list[dict[str, Any]]:
        """转换为可存入 GraphState["repo_rules"] 的字典列表。"""
        return [r.to_dict() for r in self.rules]

    def to_prompt_block(self) -> str:
        """直接渲染为可注入 System/User Prompt 的高优先级规则文本块。"""
        return format_rules_prompt_block(self.to_state_list())


def format_rules_prompt_block(rules: Sequence[dict[str, Any]]) -> str:
    """将 State 中保存的声明式规则格式化为高优先级 Prompt 块（供 planner/coder/reviewer 节点复用）。"""
    if not rules:  # 无规则时返回空串，避免在 Prompt 中插入多余标题
        return ""
    # 在首行显式声明优先级层级，告诉模型 L2 确定性规范高于 L4 概率召回的历史记忆
    sections: list[str] = ["【仓库硬性规范（L2 声明式规则，优先级高于历史经验，必须严格遵守）】"]
    for rule in rules:  # 逐条拼接每份已生效的规则文件
        src = rule.get("source_path") or "rule"  # 提取规则文件名作为溯源标题
        scope = rule.get("scope") or "always_on"  # 标注该规则是全局生效还是路径触发
        body = str(rule.get("content") or "").strip()  # 提取并清洗正文
        if not body:  # 跳过正文为空的规则
            continue
        sections.append(f"### 来自 `{src}` ({scope})\n{body}")  # 用 Markdown 三级标题清晰分段
    if len(sections) == 1:  # 如果所有规则正文都为空（只剩总标题），则返回空串
        return ""
    return "\n\n".join(sections) + "\n\n"  # 用空行分隔各规则块，末尾留空行便于直接拼接后续 Prompt


def _parse_frontmatter(raw_text: str) -> tuple[dict[str, Any], str]:
    """
    轻量解析 Markdown 顶部 YAML frontmatter（零第三方 PyYAML 依赖）。

    支持格式：
        ---
        description: 订单服务修改规范
        globs: ["app/services/*.py", "tests/test_order*.py"]
        ---
        正文内容...
    同时兼容逗号分隔字符串与 YAML 多行 `- item` 列表写法。
    """
    text = raw_text.lstrip("\ufeff")  # 剥离 Windows 编辑器可能写入的 UTF-8 BOM 头，防止 "---" 匹配失败
    if not text.startswith("---"):  # 没有 frontmatter 分隔符时，元数据为空、全文即正文
        return {}, text

    lines = text.splitlines()  # 按行切分
    if not lines or lines[0].strip() != "---":  # 首行必须严格是独立的 "---"
        return {}, text

    end_idx = None  # 查找结束分隔符 "---" 的行号
    for idx in range(1, min(len(lines), 60)):  # 限制最多向前扫描 60 行，避免把正文里的水平分割线误当成 frontmatter
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:  # 未找到闭合的 "---"，视为普通 Markdown 文档
        return {}, text

    meta_lines = lines[1:end_idx]  # 提取两个 "---" 之间的元数据行
    body = "\n".join(lines[end_idx + 1 :]).strip()  # 提取闭合符之后的规则正文
    meta: dict[str, Any] = {}  # 存放解析出的键值对
    current_list_key: str | None = None  # 记录当前正在收集的多行 YAML 列表所属键名

    for raw_line in meta_lines:  # 逐行解析 frontmatter
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):  # 跳过空行与注释行
            continue
        # 处理多行 YAML 列表项（例如 globs:\n  - app/*.py）
        if stripped.startswith("- ") and current_list_key is not None:
            val = stripped[2:].strip().strip("\"'")  # 去掉 "- " 前缀及外层引号
            if val:
                meta.setdefault(current_list_key, []).append(val)  # 追加到当前键对应的列表
            continue

        current_list_key = None  # 遇到非列表项时重置多行列表上下文
        if ":" not in stripped:  # 无冒号的行无法解析为 key: value，安全跳过
            continue
        key, raw_val = stripped.split(":", 1)  # 仅按第一个冒号切分（防止 value 中包含 URL 或时间冒号被切坏）
        key = key.strip().lower()  # 键名统一小写，提升配置容错度
        val = raw_val.strip()  # 清洗值两端空白
        if not val:  # 冒号后为空，说明下一行可能是多行 "- item" 列表
            meta[key] = []
            current_list_key = key
        elif val.startswith("[") and val.endswith("]"):  # 处理单行数组语法：["a/*.py", "b/*.py"]
            inner = val[1:-1].strip()  # 剥掉首尾方括号
            items = [
                part.strip().strip("\"'")  # 逐项去空白和引号
                for part in re.split(r",", inner)  # 按逗号分割
                if part.strip().strip("\"'")  # 过滤空项
            ]
            meta[key] = items
        else:  # 普通标量字符串值，去除可能包裹的单/双引号
            meta[key] = val.strip("\"'")

    return meta, body  # 返回 (元数据字典, 规则正文)


def _normalize_globs(meta: dict[str, Any]) -> tuple[str, ...]:
    """统一抽取 frontmatter 中的路径匹配字段（兼容 globs / paths / applyTo 三种主流写法）。"""
    raw = meta.get("globs") or meta.get("paths") or meta.get("applyto")  # 兼容 Cursor/Claude/Copilot 命名习惯
    if raw is None:  # 未配置路径限制，返回空元组表示全局生效（always_on）
        return ()
    if isinstance(raw, str):  # 字符串形态支持逗号分隔，如 "app/*.py, tests/*.py"
        return tuple(p.strip() for p in raw.split(",") if p.strip())
    if isinstance(raw, list):  # 列表形态直接转为干净的字符串元组
        return tuple(str(p).strip() for p in raw if str(p).strip())
    return ()  # 其他未知类型防御性返回空元组


def _strip_dot_slash(path: str) -> str:
    """
    将路径转为 POSIX 斜杠并剥离前导 "./"。

    注意：绝不能用 `p.lstrip("./")`，因为那会把 `.env` 或 `.repoforge/...` 的前导点号剥掉！
    """
    p = path.replace("\\", "/")  # 统一 Windows 反斜杠为 POSIX 正斜杠
    while p.startswith("./"):  # 仅精确剥离 "./" 前缀，完整保留 ".env" 等隐藏文件的前导 "."
        p = p[2:]
    return p


def _matches_any_path(globs: tuple[str, ...], active_paths: Sequence[str]) -> bool:
    """判断当前任务涉及的活跃文件列表中，是否至少有一个文件命中规则声明的 globs 模式。"""
    if not globs:  # 未限制 globs 时默认总是匹配
        return True
    normalized_paths = [_strip_dot_slash(p) for p in active_paths if p]  # 标准化全部活跃路径
    for path in normalized_paths:  # 遍历当前任务涉及的每个文件
        for pattern in globs:  # 遍历规则的每个通配符模式
            pat = _strip_dot_slash(pattern)  # 标准化通配符模式
            if fnmatch.fnmatch(path, pat):  # 标准 Unix glob 匹配（如 app/services/*.py）
                return True
            # 兼容写法：当模式以 "**/" 开头时（如 "**/*.py"），也要能匹配仓库根目录下的文件（如 "main.py"）
            if pat.startswith("**/") and fnmatch.fnmatch(path, pat[3:]):
                return True
    return False  # 没有任何活跃文件命中，说明该规则与当前任务无关


def load_declarative_rules(
    repo_root: str | Path | None,  # 代码仓库根目录路径
    *,
    active_paths: Sequence[str] = (),  # 当前任务涉及/检索到的活跃文件路径列表（用于路径触发过滤）
    max_per_file_chars: int = 2500,  # 单份规则文件的最大字符数上限，防止单文件霸占上下文
    max_total_chars: int = 6000,  # 所有 L2 规则合计的最大字符数预算，防止挤爆 Prompt 窗口
) -> DeclarativeRulesResult:
    """
    从代码仓库加载 L2 声明式规则（确定性优先级 + 路径触发 + 字符预算保护）。
    """
    result = DeclarativeRulesResult()  # 初始化空结果容器
    if not repo_root:  # 未配置仓库路径时直接返回空结果（不抛错，兼容纯内存单测）
        return result

    root = Path(repo_root).resolve()  # 规范化仓库根目录绝对路径
    if not root.is_dir():  # 目录不存在时安全返回空结果
        return result

    used_chars = 0  # 累计已消耗的规则总字符数，用于强制执行 max_total_chars 预算

    def _try_add(path: Path, *, allow_glob_filter: bool) -> None:
        """尝试读取、解析、过滤并按预算装载单个规则文件。"""
        nonlocal used_chars  # 声明修改外层累计字符计数器
        if used_chars >= max_total_chars or not path.is_file():  # 预算已满或文件不存在则直接返回
            return
        try:
            raw = path.read_text(encoding="utf-8", errors="replace").strip()  # 容错读取规则文本
        except OSError:  # 权限异常或瞬时 IO 失败时跳过该文件，不中断主流程
            return
        if not raw:  # 空文件忽略
            return

        rel = path.relative_to(root).as_posix()  # 计算相对仓库根目录的 POSIX 路径作为规则标识
        meta, body = _parse_frontmatter(raw)  # 分离顶部 YAML 元数据与规则正文
        if not body:  # 只有 frontmatter 没有正文时跳过
            return

        # 仅规则目录（.repoforge/rules/*.md）启用路径过滤；根目录 REPOFORGE.md 永远作为 always_on 必加载
        globs = _normalize_globs(meta) if allow_glob_filter else ()
        if globs and not _matches_any_path(globs, active_paths):  # 有路径限定但未命中当前活跃文件
            result.skipped_unmatched.append(rel)  # 记录跳过日志，便于可观测排查
            return

        remaining = max_total_chars - used_chars  # 计算剩余可用总字符预算
        limit = min(max_per_file_chars, remaining)  # 取“单文件上限”和“剩余总预算”的较小值
        truncated = len(body) > limit  # 判断是否触发截断
        content = body[:limit].rstrip() + ("\n...[已截断]" if truncated else "")  # 超长时平滑截断并显式标注
        used_chars += len(content)  # 扣除已用预算

        result.rules.append(
            LoadedRule(
                source_path=rel,  # 来源路径
                scope="path_scoped" if globs else "always_on",  # 标注加载作用域
                content=content,  # 最终注入的正文
                globs=globs,  # 触发模式
                description=str(meta.get("description") or ""),  # 元数据简介
                truncated=truncated,  # 截断标记
            )
        )

    # 1. 按优先级加载根目录常驻规则（Always-on）：REPOFORGE.md -> AGENTS.md -> CLAUDE.md
    for filename in ROOT_RULE_FILENAMES:
        _try_add(root / filename, allow_glob_filter=False)

    # 2. 加载规则子目录中的模块化规则（含 /learn 沉淀的 learned-*.md，支持按路径渐进触发）
    for rel_dir in RULE_DIRECTORIES:
        rule_dir = root / rel_dir
        if not rule_dir.is_dir():  # 目录不存在直接跳过
            continue
        for md_file in sorted(rule_dir.glob("*.md")):  # 按文件名排序确保确定性加载顺序；自动忽略 .md.disabled 回滚文件
            _try_add(md_file, allow_glob_filter=True)

    return result  # 返回完整的 L2 规则加载结果
