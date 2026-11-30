from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class Config:
    db_path: str
    admin_key: str
    token_secret: bytes                      # server-side key for HMAC-hashing device tokens
    max_body_bytes: int = 64 * 1024
    max_readings: int = 500
    max_query_rows: int = 10_000
    max_buckets: int = 10_000
    max_age_s: float = 30 * 24 * 3600        # oldest accepted reading
    max_future_skew_s: float = 300           # newest accepted reading (clock skew)
    rate_capacity: float = 20                # per-device token bucket
    rate_refill_per_s: float = 10
    authfail_capacity: float = 10            # per-client-IP bucket consumed by failed auth
    authfail_refill_per_s: float = 0.5
    request_timeout_s: float = 10
    monotonic: Callable[[], float] = field(default=time.monotonic)
    wall_clock: Callable[[], float] = field(default=time.time)
    log_requests: bool = False

    def __post_init__(self) -> None:
        if len(self.admin_key) < 16:
            raise ValueError("admin_key must be at least 16 characters")
        if len(self.token_secret) < 16:
            raise ValueError("token_secret must be at least 16 bytes")
