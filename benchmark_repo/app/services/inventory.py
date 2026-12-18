"""库存服务。评测用例 bug-004（竞态）的答案在此。"""

from __future__ import annotations

INVENTORY = {"widget": 100}


def decrement(sku: str, qty: int) -> int:
    """扣减库存。注意：没有并发保护（bug-004 要修的竞态）。"""
    INVENTORY[sku] -= qty
    return INVENTORY[sku]
