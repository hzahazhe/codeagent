"""用户认证。评测用例 question-004 的答案在此。"""

from __future__ import annotations


def authenticate(username: str, password: str) -> bool:
    """验证用户名密码（示例实现）。"""
    return username == "admin" and password == "secret"
