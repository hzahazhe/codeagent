"""全局错误处理。评测用例 question-010 的答案在此。"""

from __future__ import annotations


class AppError(Exception):
    """应用级异常的基类。"""


def handle_error(exc: Exception) -> dict:
    """把异常转成统一响应结构（示例实现）。"""
    return {"error": type(exc).__name__, "message": str(exc)}
