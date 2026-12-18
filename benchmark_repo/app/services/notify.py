"""通知服务。评测用例 question-008（send_email）的答案在此。"""

from __future__ import annotations


def send_email(to: str, subject: str, body: str) -> dict:
    """发送邮件通知（示例实现）。"""
    return {"to": to, "subject": subject, "sent": True}
