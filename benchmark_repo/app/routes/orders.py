"""订单路由。评测用例 question-001 的答案在此（create_order）。"""

from __future__ import annotations

from app.services.order import create_order


def register_routes(app):
    """注册订单相关路由（示例实现）。"""
    app.route("/orders", methods=["POST"])(create_order)
