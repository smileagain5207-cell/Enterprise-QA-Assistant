"""进程内滑动窗口限流（登录爆破防护）。

为什么不用 Redis：本项目 api 是单 worker（Dockerfile 刻意指定 --workers 1），
进程内计数已足够；若将来上多 worker，把 `_hits` 换成 Redis 计数器即可，
接口保持一致（`hit()` / `is_blocked()` / `reset()`）。
"""

from __future__ import annotations

import time
from collections import defaultdict, deque


class SlidingWindowLimiter:
    def __init__(self, max_attempts: int, window_seconds: int) -> None:
        self.max_attempts = max(1, max_attempts)
        self.window_seconds = max(1, window_seconds)
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, key: str, now: float) -> deque[float]:
        dq = self._hits[key]
        cutoff = now - self.window_seconds
        while dq and dq[0] < cutoff:
            dq.popleft()
        return dq

    def retry_after(self, key: str) -> int:
        """还需等多少秒才解封；0 表示未封。"""
        now = time.monotonic()
        dq = self._prune(key, now)
        if len(dq) < self.max_attempts:
            return 0
        # 最早一次记录滑出窗口即可解封
        return max(1, int(dq[0] + self.window_seconds - now) + 1)

    def is_blocked(self, key: str) -> bool:
        return self.retry_after(key) > 0

    def hit(self, key: str) -> None:
        now = time.monotonic()
        dq = self._prune(key, now)
        dq.append(now)

    def reset(self, key: str) -> None:
        self._hits.pop(key, None)

    def clear(self) -> None:
        self._hits.clear()
