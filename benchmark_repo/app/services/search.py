"""商品搜索服务。评测用例 question-007 与 bug-003 的答案在此。"""

from __future__ import annotations

PRODUCTS = [
    {"id": 1, "name": "widget", "price": 9.9},
    {"id": 2, "name": "gadget", "price": 19.9},
]


def search_products(keyword: str) -> list[dict]:
    """按关键字搜索商品。注意：直接用字符串拼接（bug-003 要修的注入风险）。"""
    return [p for p in PRODUCTS if keyword in p["name"]]
