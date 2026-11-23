"""密码策略与限流的单元测试。"""

from __future__ import annotations

import pytest

from app.passwords import password_problem
from app.ratelimit import SlidingWindowLimiter


@pytest.mark.parametrize(
    "pwd,reason",
    [
        ("Ab1", "too_short"),
        ("abcdefgh", "no_digit"),
        ("12345678", "no_letter"),
        ("admin12345", "common"),
        ("alice2024", "contains_email"),
    ],
)
def test_password_rejected(pwd: str, reason: str) -> None:
    assert password_problem(pwd, 8, "alice@test.local") is not None, reason


def test_password_ok() -> None:
    assert password_problem("Str0ngPass", 8, "alice@test.local") is None


def test_limiter_blocks_after_threshold() -> None:
    lim = SlidingWindowLimiter(max_attempts=3, window_seconds=60)
    key = "1.2.3.4|a@b.c"
    assert not lim.is_blocked(key)
    for _ in range(3):
        lim.hit(key)
    assert lim.is_blocked(key)
    assert lim.retry_after(key) > 0


def test_limiter_reset() -> None:
    lim = SlidingWindowLimiter(max_attempts=2, window_seconds=60)
    key = "k"
    lim.hit(key)
    lim.hit(key)
    assert lim.is_blocked(key)
    lim.reset(key)
    assert not lim.is_blocked(key)


def test_limiter_per_key_isolated() -> None:
    lim = SlidingWindowLimiter(max_attempts=1, window_seconds=60)
    lim.hit("a")
    assert lim.is_blocked("a")
    assert not lim.is_blocked("b")
