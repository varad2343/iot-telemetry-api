"""Thread-safe token-bucket rate limiter with an injectable clock."""
from __future__ import annotations

import math
import threading
from typing import Callable


class RateLimiter:
    def __init__(self, capacity: float, refill_per_s: float, clock: Callable[[], float],
                 max_keys: int = 100_000) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self.capacity = float(capacity)
        self.refill = float(refill_per_s)
        self.clock = clock
        self.max_keys = max_keys
        self._buckets: dict[str, tuple[float, float]] = {}   # key -> (tokens, last_time)
        self._lock = threading.Lock()

    def _refilled(self, key: str, now: float) -> float:
        tokens, last = self._buckets.get(key, (self.capacity, now))
        return min(self.capacity, tokens + max(0.0, now - last) * self.refill)

    def acquire(self, key: str) -> tuple[bool, float]:
        """Take one token. Returns (allowed, retry_after_seconds)."""
        with self._lock:
            now = self.clock()
            tokens = self._refilled(key, now)
            if tokens >= 1.0:
                self._buckets[key] = (tokens - 1.0, now)
                allowed, retry = True, 0.0
            else:
                self._buckets[key] = (tokens, now)
                allowed = False
                retry = math.inf if self.refill <= 0 else (1.0 - tokens) / self.refill
            if len(self._buckets) > self.max_keys:   # bound memory: drop full (idle) buckets
                for k in [k for k, (t, _) in self._buckets.items() if t >= self.capacity]:
                    del self._buckets[k]
            return allowed, retry

    def peek(self, key: str) -> float:
        with self._lock:
            return self._refilled(key, self.clock())
