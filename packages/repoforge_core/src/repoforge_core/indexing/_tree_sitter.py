"""
Tree-sitter 符号提取器 ─────────────────────────────────────

用 Tree-sitter 从**非 Python** 语言的源码里提取符号（类、函数、方法、导入），
替代原先的"行窗口切块"——这样 TypeScript / JavaScript / Go / Rust / Java 等
语言也能像 Python 一样有符号级索引，而不仅是文本块。

设计说明：
- **Python 仍用标准库 `ast`**：`ast` 是 Python 官方解析器，能精确拿到
  docstring、签名、装饰器，tree-sitter 的 Python 语法树反而要手动拼这些。
  所以 Python 走 ast，其它语言走 tree-sitter。
- **跨语言节点类型映射**：不同语言的 tree-sitter 节点名不同（Go 是
  `type_declaration`，TS 是 `class_declaration`），这里维护一张映射表。
- **提取失败即回退**：语法错误、语言不支持时，调用方回退到行窗口切块，
  保证"任何文件都能入索引"。

Tree-sitter 是 C 库，通过 `tree_sitter_language_pack` 提供预编译的
各语言语法。本模块把它封装成"输入源码 → 输出符号列表"的纯函数，
便于单测和替换。
"""

# 启用延迟类型求值（PEP 563），允许在类型标注中使用 `ExtractedModule | None` 等现代语法
from __future__ import annotations

from dataclasses import dataclass  # 标准库数据类，用于定义不可变的符号提取结果对象
from typing import Any  # Tree-sitter 节点来自第三方 C 扩展库，此处用 Any 避免强绑定运行时类型

# 语言名（本项目 LANGUAGE_BY_SUFFIX 里的名字）→ tree-sitter 语言名
# 大部分一致，个别有差异（如 csharp → c_sharp）
# 使用显式白名单映射既能修正命名差异，也清晰标明了当前支持的非 Python 语言范围
_LANG_ALIAS: dict[str, str] = {
    "csharp": "c_sharp",  # C# 在 tree-sitter-language-pack 中的语法包名带下划线
    "javascript": "javascript",  # JavaScript 语法包
    "typescript": "typescript",  # TypeScript 语法包
    "go": "go",  # Go 语法包
    "rust": "rust",  # Rust 语法包
    "java": "java",  # Java 语法包
    "ruby": "ruby",  # Ruby 语法包
    "php": "php",  # PHP 语法包
    "c": "c",  # C 语法包
    "cpp": "cpp",  # C++ 语法包
    "kotlin": "kotlin",  # Kotlin 语法包
    "swift": "swift",  # Swift 语法包
}


# 跨语言的"类/函数/方法/导入"节点类型名
# 为什么用 frozenset？1) 不可变防止运行期误改；2) `in` 成员判断平均时间复杂度为 O(1)
_CLASS_NODE_TYPES = frozenset(
    {
        "class_declaration",  # TS/JS/Java 的类声明节点
        "type_declaration",  # Go（struct/interface）的类型声明节点
        "class_definition",  # Python/Ruby 的类定义节点
        "struct_item",  # Rust 的结构体定义节点
        "enum_item",  # Rust 的枚举定义节点（在 Rust 中 enum 可承载方法，语义近似类）
        "class",  # PHP 的类节点
    }
)

# 注意：Go 的方法声明叫 method_declaration，TS 的方法叫 method_definition，
# 两者都要涵盖。Go 的方法靠 receiver 判断（不嵌套在 type_declaration 里）。
_FUNCTION_NODE_TYPES = frozenset(
    {
        "function_declaration",  # TS/JS 的普通函数声明
        "function_definition",  # Python 的 def 函数定义
        "method_definition",  # TS/JS 类方法 / Ruby 方法定义
        "method_declaration",  # Java/Kotlin/Go 方法声明
        "func_declaration",  # Go 顶层函数声明
        "function_item",  # Rust 函数定义
        "arrow_function",  # TS/JS 箭头函数（仅取命名变量）
        "function",  # PHP 函数声明
    }
)

# 跨语言的导入语句节点集合，用于抽取模块间的依赖边（IMPORTS）
_IMPORT_NODE_TYPES = frozenset(
    {
        "import_statement",  # Python/TS/JS/Go 的导入语句
        "import_declaration",  # TS/JS/Go 的导入声明
        "use_declaration",  # Rust 的 `use crate::...` 声明
        "import",  # Java 的导入节点
    }
)

# 名字可能出现的子节点类型（不同语言差异很大）
# 例如：普通函数名是 identifier，Go 类型名是 type_identifier，TS 方法名是 property_identifier
_NAME_NODE_TYPES = frozenset(
    {
        "identifier",  # 最常见的变量/函数/类标识符
        "type_identifier",  # Go/Rust/TS 等语言中的类型名标识符
        "field_identifier",  # 结构体字段或方法绑定名标识符
        "property_identifier",  # JS/TS 类方法、对象属性名标识符
    }
)


@dataclass(frozen=True)  # frozen=True 使其不可变（值对象），防止下游意外篡改提取结果
class ExtractedSymbol:
    """从源码中提取出的一个符号。"""

    name: str  # 符号名称（类名、函数名或方法名）
    kind: str  # "class" | "function" | "method"
    start_line: int  # 符号起始行号（1-based，已从 tree-sitter 的 0-based 转换）
    end_line: int  # 符号结束行号（1-based）
    signature: str | None = None  # 符号首行签名摘要（用于展示与符号检索）


@dataclass(frozen=True)  # 不可变模块提取结果容器，聚合单文件的全部符号与导入依赖
class ExtractedModule:
    """一个源文件提取出的全部符号与导入。"""

    symbols: list[ExtractedSymbol]  # 文件中提取出的类、函数、方法列表
    imports: list[str]  # 文件中提取出的外部依赖模块/路径名列表


def _parser_for(language: str):
    """取指定语言的 tree-sitter parser；不支持则返回 None。"""
    # 先查别名表做名称归一化；未在别名表中的语言名直接透传尝试加载
    ts_lang = _LANG_ALIAS.get(language, language)
    try:
        # 延迟导入（Lazy Import）：仅在实际解析非 Python 文件时才加载 C 扩展包，
        # 避免未安装该可选依赖时阻断整个包的导入或启动
        import tree_sitter_language_pack as tlp

        # 从预编译语言包获取对应语言的 tree-sitter Parser 实例
        return tlp.get_parser(ts_lang)
    except Exception:  # noqa: BLE001 - 语言不支持 / pack 未装
        # 优雅降级：返回 None，由调用方回退到行窗口切块
        return None


def extract_symbols(language: str, source: bytes) -> ExtractedModule | None:
    """
    用 tree-sitter 提取符号。

    返回 ExtractedModule；语言不支持或解析失败返回 None，
    调用方应回退到行窗口切块。
    """
    # 第一步：获取对应语言的解析器；不支持则立刻返回 None 走兜底逻辑
    parser = _parser_for(language)
    if parser is None:
        return None

    try:
        # 第二步：调用 C 底层解析器将源码字节串构建为具体语法树（CST/AST）
        # 注意 tree-sitter 要求输入 bytes（其偏移量 start_byte/end_byte 基于 UTF-8 字节）
        tree = parser.parse(source)
    except Exception:  # noqa: BLE001 - 解析崩溃（罕见的语法边缘）
        return None

    # Tree-sitter 具备容错解析能力（局部语法错仍能解析其它函数），
    # 但如果根节点报错且完全没有子节点，说明整份文件不可解析，交回行窗口兜底
    if tree.root_node.has_error and not tree.root_node.children:
        # 整个文件都解析不了，交给行窗口兜底
        return None

    # 准备收集当前文件提取出的符号与导入目标
    symbols: list[ExtractedSymbol] = []
    imports: list[str] = []

    def _walk(node: Any) -> None:
        # 深度优先遍历（DFS）语法树节点，按节点类型分派提取逻辑
        node_type = node.type

        if node_type in _CLASS_NODE_TYPES:
            # 命中类/结构体/接口节点：尝试提取名称
            name = _node_name(node)
            if name:
                symbols.append(
                    ExtractedSymbol(
                        name=name,  # 类/类型名称
                        kind="class",  # 统一归类为 class
                        # tree-sitter 的 point 为 (row, col) 且 0-based，+1 转为编辑器通用的 1-based 行号
                        start_line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                        signature=_node_signature(node, source),  # 截取首行作为签名
                    )
                )
        elif node_type in _FUNCTION_NODE_TYPES:
            # 命中函数/方法节点：尝试提取名称（匿名箭头函数可能提取不到名称而被自然过滤）
            name = _node_name(node)
            if name:
                # 方法 vs 函数：看父节点是不是类（或语言特有的 method_declaration）
                kind = "method" if _is_method(node) else "function"
                symbols.append(
                    ExtractedSymbol(
                        name=name,  # 函数/方法名称
                        kind=kind,  # 区分 method 与顶层 function
                        start_line=node.start_point[0] + 1,  # 1-based 起始行
                        end_line=node.end_point[0] + 1,  # 1-based 结束行
                        signature=_node_signature(node, source),  # 首行签名
                    )
                )
        elif node_type in _IMPORT_NODE_TYPES:
            # 命中导入语句：抽取依赖模块路径/名称并批量追加
            imports.extend(_import_targets(node, source))

        # 只遍历 named_children（具名语法节点），跳过括号、逗号、分号等标点 token，显著减少无效递归
        for child in node.named_children:
            _walk(child)

    # 从语法树根节点启动递归遍历
    _walk(tree.root_node)

    # 若整份文件既没有提取出任何符号也没有导入（如纯配置文件/数据脚本），返回 None 让上层改用行窗口切块
    if not symbols and not imports:
        return None

    # 封装并返回不可变的模块提取结果
    return ExtractedModule(symbols=symbols, imports=imports)


def _node_name(node: Any) -> str | None:
    """从节点里提取名字（不同语言存名字的字段不同）。"""
    # 兼容某些测试桩或自定义包装节点直接暴露 `.name` 属性的情况
    name = getattr(node, "name", None)
    if name is not None:
        return name
    # 名字在子节点里（Go type_declaration→type_spec→type_identifier、
    # TS method_definition→property_identifier 等），递归一层找
    for child in node.named_children:
        # 第一层子节点命中标识符类型时直接解码其源码文本返回
        if getattr(child, "type", "") in _NAME_NODE_TYPES:
            text = _source_text(child)
            if text:
                return text
        # Go: type_declaration → type_spec → type_identifier（再深一层）
        # 只向下探测两层，既覆盖 Go/Java 等包了一层 spec 的语法，又防止误抓函数体内部的局部变量名
        for grand in child.named_children:
            if getattr(grand, "type", "") in _NAME_NODE_TYPES:
                text = _source_text(grand)
                if text:
                    return text
    # 未能找到合法标识符名称（例如匿名函数）时返回 None
    return None


def _is_method(node: Any) -> bool:
    """判断函数节点是不是类的方法。"""
    # 方式一：父节点（或祖先）是类声明（TS/JS/Ruby 的类方法嵌套在类里）
    parent = getattr(node, "parent", None)
    # 沿 parent 指针向上回溯整个祖先链（因为方法可能被包在 class_body / block 节点里）
    while parent is not None:
        if getattr(parent, "type", "") in _CLASS_NODE_TYPES:
            return True
        parent = getattr(parent, "parent", None)
    # 方式二：Go 的方法靠 receiver（func (s *Server) Start），方法声明是
    # 平级的 method_declaration，不嵌套在 type_declaration 里
    return getattr(node, "type", "") == "method_declaration"


def _source_text(node: Any) -> str:
    """从节点取源码文本（tree-sitter 节点本身不含文本，需查 bytes）。"""
    # 新版 py-tree-sitter 节点提供 `.text`（返回对应源码切片的 bytes）
    text = getattr(node, "text", None)
    if text is not None:
        # 使用 errors="replace" 容错解码，防止遇到非标准 UTF-8 字节导致索引流程崩溃
        return text.decode("utf-8", errors="replace") if isinstance(text, bytes) else str(text)
    # 节点无文本属性时返回空串
    return ""


def _node_signature(node: Any, source: bytes) -> str | None:
    """截取节点首行作为签名（tree-sitter 无法还原完整签名，取首行足够）。"""
    try:
        # 按字节偏移从原始源码切片，最多取 200 字节避免极端超长压缩行占用过多存储
        start = node.start_byte
        end = min(node.end_byte, start + 200)
        # UTF-8 容错解码后，按第一个换行符切分，仅保留声明所在的首行
        first_line = source[start:end].decode("utf-8", errors="replace").split("\n", 1)[0]
        # 去掉首尾空白并再次限长 200 字符；若为空串则返回 None
        return first_line.strip()[:200] or None
    except Exception:  # noqa: BLE001
        # 任何切片/属性异常都安全降级为无签名，不影响主流程
        return None


def _import_targets(node: Any, source: bytes) -> list[str]:
    """
    从 import 节点提取目标模块名。

    处理两种常见形式：
    - `from './foo'`（TS/JS）→ 目标在 string 子节点
    - `import "fmt"`（Go）/ `import os`（Python）→ 目标在标识符或字符串
    """
    # 收集当前 import 节点下解析出的全部依赖模块路径/名字
    targets: list[str] = []
    # 优先看子节点里的字符串字面量（from '...' / import "..."）
    for child in node.named_children:
        # JS/TS 用 `string`，Go 用 `interpreted_string_literal`
        if getattr(child, "type", "") in ("string", "interpreted_string_literal"):
            # 去掉外层的单引号、双引号或反引号，得到干净的模块路径
            text = _source_text(child).strip("\"'`")
            if text:
                targets.append(text)
        else:
            # 递归下钻复合导入节点（例如 Go 的 `import ( "fmt" \n "os" )` 块）
            targets.extend(_import_targets(child, source))

    if not targets:
        # 兜底：正则匹配 import 后的标识符（覆盖 Java `import com.foo.Bar;`、Rust/Python 等非字符串形式）
        import re  # 仅在兜底分支触发时局部导入

        # 获取当前节点完整源码文本并提取 `import` 关键字后的第一个路径/标识符
        text = _source_text(node)
        m = re.search(r"import\s+[\"']?([\w./\-]+)", text)
        if m:
            targets.append(m.group(1))

    # 过滤掉可能的空字符串，返回干净的依赖目标列表
    return [t for t in targets if t]
