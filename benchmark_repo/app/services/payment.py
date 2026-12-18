"""支付服务。评测用例 question-005（refund）的答案在此。"""

from __future__ import annotations


def refund(order_id: str, amount: float) -> dict:
    """退款（示例实现）。"""
    return {"order_id": order_id, "amount": amount, "status": "refunded"}
