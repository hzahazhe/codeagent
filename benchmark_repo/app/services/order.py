"""订单服务。评测用例 question-002 与 bug-001 的答案在此。

注意：这里刻意埋了一个 Bug——负数金额没有校验（bug-001 要修的就是这个）。
"""

from __future__ import annotations


def create_order(items: list[dict]) -> dict:
    """创建订单（示例实现，尚未校验负数金额）。"""
    total = calculate_total(items)
    return {"items": items, "total": total}


def calculate_total(items: list[dict]) -> float:
    """计算订单总价。question-002 的答案。"""
    return sum(item.get("price", 0) * item.get("qty", 0) for item in items)
