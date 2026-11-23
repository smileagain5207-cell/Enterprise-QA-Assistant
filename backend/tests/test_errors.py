"""错误出口的单元测试：对外文案绝不能带内部细节。"""

from __future__ import annotations

from app.errors import INTERNAL_ERROR_MESSAGE, public_message

SENSITIVE = ["SELECT", "postgresql://", "10.0.0.1", "/data/uploads", "Traceback"]


def test_public_message_is_fixed_text() -> None:
    exc = RuntimeError("SELECT * FROM users; host=10.0.0.1; dsn=postgresql://u:p@h/db")
    msg = public_message(exc)
    assert msg == INTERNAL_ERROR_MESSAGE
    for s in SENSITIVE:
        assert s not in msg


def test_public_message_tolerates_none() -> None:
    assert public_message(None) == INTERNAL_ERROR_MESSAGE
