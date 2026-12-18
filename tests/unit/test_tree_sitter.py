"""
Tree-sitter 符号提取测试 ─────────────────────────────────────

设计文档 §13 要求代码索引用 Tree-sitter 提取符号（class/function/method/import）。
Python 用标准库 `ast`（更精确），这里测的是**非 Python 语言**的 Tree-sitter 提取：

1. TypeScript：类 / 方法 / 函数 / from 导入
2. Go：struct / 方法（receiver）/ 函数 / import
3. 语法错误 / 不支持语言 → 干净地返回 None（调用方回退行窗口）
"""

from __future__ import annotations

from repoforge_core.indexing._tree_sitter import extract_symbols


def test_extract_typescript_symbols():
    """TS 应提取 class / method / function，并识别 from 导入。"""
    source = b"""
import { foo } from './foo'

class User {
    greet() { return 'hi'; }
}

function topLevel(a, b) {
    return a + b;
}
"""
    module = extract_symbols("typescript", source)

    assert module is not None
    by_name = {s.name: s for s in module.symbols}
    assert by_name["User"].kind == "class"
    assert by_name["greet"].kind == "method"
    assert by_name["topLevel"].kind == "function"
    assert "./foo" in module.imports


def test_extract_go_symbols():
    """Go 应提取 struct（class）、receiver 方法、函数，并识别 import。"""
    source = b"""
package main

import "fmt"

type Server struct {
    Port int
}

func (s *Server) Start() {
    fmt.Println(s.Port)
}

func main() {
}
"""
    module = extract_symbols("go", source)

    assert module is not None
    by_name = {s.name: s for s in module.symbols}
    assert by_name["Server"].kind == "class"
    # Go 的方法靠 receiver 判断，不嵌套在 struct 里
    assert by_name["Start"].kind == "method"
    assert by_name["main"].kind == "function"
    assert "fmt" in module.imports


def test_extract_javascript_symbols():
    """JS 也应能提取 class 和 function。"""
    source = b"""
class Car {
    drive() {}
}

function helper() {}
"""
    module = extract_symbols("javascript", source)

    assert module is not None
    kinds = {s.name: s.kind for s in module.symbols}
    assert kinds["Car"] == "class"
    assert kinds["drive"] == "method"
    assert kinds["helper"] == "function"


def test_extract_unsupported_language_returns_none():
    """不支持的 language 名应干净地返回 None，而不是抛异常。"""
    result = extract_symbols("brainfuck", b"+++[>+++<-]>.")
    assert result is None


def test_extract_garbage_returns_none():
    """完全无法解析的源码返回 None（调用方回退行窗口）。"""
    result = extract_symbols("python", b"\x00\x01\x02 this is not valid python at all")
    assert result is None


def test_extract_line_numbers_are_one_based():
    """行号应是 1-based（tree-sitter 是 0-based，要 +1）。"""
    source = b"\n\n\nclass Foo:\n    pass\n"
    module = extract_symbols("python", source)
    assert module is not None
    foo = module.symbols[0]
    assert foo.start_line == 4  # 第 4 行，不是第 3 行（0-based）
