"""折扣服务。评测用例 bug-002（除零）的答案在此。"""

from __future__ import annotations


def apply_discount(price: float, percent: float) -> float:
    """应用折扣。注意：percent 为 0 时会除零（bug-002 要修的）。"""
    return price - price / (100 / percent)
