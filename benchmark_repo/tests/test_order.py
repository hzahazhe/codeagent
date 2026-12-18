"""订单服务测试。bug-001 修复后，这些测试应该通过。"""

from app.services.order import calculate_total, create_order


def test_calculate_total():
    items = [{"price": 10, "qty": 2}, {"price": 5, "qty": 1}]
    assert calculate_total(items) == 25


def test_create_order_rejects_negative_amount():
    # bug-001 修复后：负数金额应该被拒绝
    items = [{"price": -10, "qty": 1}]
    result = create_order(items)
    assert result.get("error") is not None
