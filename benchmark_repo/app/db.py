"""数据库连接配置。

评测用例 question-003 会问"数据库连接在哪配置"，答案就是这里的 get_engine。
"""

from __future__ import annotations


def get_engine(url: str = "postgresql://localhost/repoforge"):
    """返回数据库引擎（示例实现，实际项目用 SQLAlchemy）。"""
    return {"url": url, "dialect": url.split(":")[0]}
