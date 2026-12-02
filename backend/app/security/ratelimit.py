"""Small in-memory limiters for sign-in and account endpoints.

They are per process, which is right for this single-server app. They slow guessing and mail abuse; the keys
themselves are long random strings, so brute force is not the main protection.
"""

import time
from collections import defaultdict, deque
from collections.abc import Callable


class FailureLimiter:
    """Blocks a client after too many failures inside a window (successes reset it)."""

    def __init__(self, max_failures: int = 8, window_s: float = 600, clock: Callable[[], float] = time.monotonic):
        self.max_failures, self.window_s, self._clock = max_failures, window_s, clock
        self._fails: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, key: str) -> deque[float]:
        q = self._fails[key]
        cutoff = self._clock() - self.window_s
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def retry_after(self, key: str) -> int:
        """Seconds until the client may try again, or 0 if it may try now."""
        q = self._prune(key)
        if len(q) < self.max_failures:
            return 0
        return max(1, int(q[0] + self.window_s - self._clock()) + 1)

    def fail(self, key: str) -> None:
        self._prune(key).append(self._clock())

    def reset(self, key: str) -> None:
        self._fails.pop(key, None)


class HitLimiter:
    """At most `limit` events per key per window (for endpoints that send mail)."""

    def __init__(self, limit: int, window_s: float, clock: Callable[[], float] = time.monotonic):
        self.limit, self.window_s, self._clock = limit, window_s, clock
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        q = self._hits[key]
        now = self._clock()
        while q and q[0] < now - self.window_s:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True
