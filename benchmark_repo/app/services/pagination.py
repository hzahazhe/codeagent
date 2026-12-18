"""分页服务。评测用例 bug-007（off-by-one）的答案在此。"""

from __future__ import annotations


def paginate(items: list, page: int, size: int) -> list:
    """分页。注意：边界计算有 off-by-one（bug-007 要修的）。"""
    start = page * size
    return items[start : start + size]
