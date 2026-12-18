"""折扣服务测试。bug-002 修复后，这些测试应该通过。"""

from app.services.discount import apply_discount


def test_apply_discount_normal():
    assert apply_discount(100, 10) == 90


def test_apply_discount_zero_percent_no_divide_by_zero():
    # bug-002 修复后：percent 为 0 不应除零崩溃
    assert apply_discount(100, 0) == 100
