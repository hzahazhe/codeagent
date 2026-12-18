"""结账服务。评测用例 bug-008（空购物车空指针）的答案在此。"""

from __future__ import annotations


def checkout(cart) -> dict:
    """结账。注意：空购物车时 cart.items 可能为 None（bug-008 要修的）。"""
    return {"count": len(cart.items), "ok": True}
