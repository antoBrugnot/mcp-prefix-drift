"""Politeness primitives. See DISCLOSURE.md — these are not optional.

This tool points at other people's production infrastructure. The defaults here
are deliberately conservative and deliberately awkward to raise.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import ClassVar
from urllib.parse import urlparse

log = logging.getLogger("prefixdrift")

# At most this many requests per second, per host, across the whole process.
DEFAULT_RATE_PER_SEC = 2.0
# Hard ceiling on total requests spent on one server in one audit. A full audit
# should be indistinguishable from a handful of ordinary clients connecting.
DEFAULT_REQUEST_BUDGET = 96


class BudgetExhausted(RuntimeError):
    """Raised when an audit would exceed its per-server request budget."""


class RateLimiter:
    """Process-wide token bucket, one per host, shared across connections."""

    # One limiter per host, shared by every connection and every identity that
    # targets it: the 2 req/s cap in DISCLOSURE.md applies to hosts, not to
    # callers.
    _limiters: ClassVar[dict[str, RateLimiter]] = {}
    _registry_lock = threading.Lock()

    def __init__(self, rate_per_sec: float = DEFAULT_RATE_PER_SEC) -> None:
        if rate_per_sec <= 0:
            raise ValueError("rate_per_sec must be positive")
        self._min_interval = 1.0 / rate_per_sec
        self._next_allowed = 0.0
        self._lock = threading.Lock()

    @classmethod
    def for_url(cls, url: str, rate_per_sec: float = DEFAULT_RATE_PER_SEC) -> RateLimiter:
        """The limiter for this URL's host, creating it on first use.

        Limiters are per host and shared process-wide, so every connection to a
        host queues behind the same bucket. If a later caller asks for a
        different rate the existing limiter is re-rated rather than bypassed —
        one host, one bucket, always.
        """
        host = urlparse(url).netloc.lower()
        with cls._registry_lock:
            limiter = cls._limiters.get(host)
            if limiter is None:
                limiter = cls(rate_per_sec)
                cls._limiters[host] = limiter
            else:
                limiter.set_rate(rate_per_sec)
            return limiter

    def set_rate(self, rate_per_sec: float) -> None:
        if rate_per_sec <= 0:
            raise ValueError("rate_per_sec must be positive")
        with self._lock:
            self._min_interval = 1.0 / rate_per_sec

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                if now >= self._next_allowed:
                    self._next_allowed = max(now, self._next_allowed) + self._min_interval
                    return
                wait = self._next_allowed - now
            time.sleep(wait)

    def penalize(self, seconds: float) -> None:
        """Push the next allowed slot out, e.g. after a Retry-After."""
        with self._lock:
            self._next_allowed = max(self._next_allowed, time.monotonic() + seconds)


class RequestBudget:
    def __init__(self, limit: int = DEFAULT_REQUEST_BUDGET) -> None:
        self.limit = limit
        self.spent = 0
        self._lock = threading.Lock()

    def spend(self, n: int = 1) -> None:
        with self._lock:
            if self.spent + n > self.limit:
                raise BudgetExhausted(
                    f"request budget exhausted ({self.spent}/{self.limit}); "
                    "lower --samples/--connections or raise --request-budget"
                )
            self.spent += n

    def remaining(self) -> int:
        with self._lock:
            return self.limit - self.spent
