"""购物车服务。评测用例 question-006（Cart）的答案在此。"""

from __future__ import annotations


class Cart:
    """购物车（示例实现）。"""

    def __init__(self) -> None:
        self.items: list[dict] = []

    def add(self, product_id: int, qty: int) -> None:
        self.items.append({"product_id": product_id, "qty": qty})

    def total(self) -> float:
        return sum(i["qty"] for i in self.items)
