"""密码强度校验。"""

from __future__ import annotations

import re

# 常见弱口令（登录后立即被撞库的首选目标）
_COMMON = {
    "admin12345",
    "12345678",
    "123456789",
    "password",
    "password1",
    "qwerty123",
    "abc12345",
    "admin123",
    "11111111",
    "88888888",
}


def password_problem(password: str, min_length: int = 8, email: str = "") -> str | None:
    """返回不合格原因；合格返回 None。"""
    if len(password) < min_length:
        return f"密码至少 {min_length} 位"
    if len(password) > 128:
        return "密码不能超过 128 位"
    if password.lower() in _COMMON:
        return "密码过于常见，请换一个"
    if not re.search(r"[A-Za-z]", password):
        return "密码需包含字母"
    if not re.search(r"\d", password):
        return "密码需包含数字"
    if email:
        local = email.split("@")[0].lower()
        if local and local in password.lower():
            return "密码不能包含邮箱用户名"
    return None
