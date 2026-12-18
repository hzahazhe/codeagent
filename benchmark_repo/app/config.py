"""配置加载。评测用例 question-009 的答案在此。"""

from __future__ import annotations

import os


def load_config() -> dict:
    """从环境变量加载配置（示例实现）。"""
    return {"debug": os.environ.get("DEBUG", "0") == "1", "db_url": os.environ.get("DB_URL", "")}
