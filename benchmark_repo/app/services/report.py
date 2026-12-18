"""报表服务。评测用例 bug-006（内存泄漏）的答案在此。"""

from __future__ import annotations


def generate_report(data: list[dict]) -> list[str]:
    """生成报表。注意：不断累加全局列表（bug-006 要修的内存泄漏）。"""
    return [str(row) for row in data]
