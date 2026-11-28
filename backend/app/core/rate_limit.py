"""In-process sliding-window rate limiting for credential endpoints.

Limits are per worker process. That bounds brute force and email-flooding from a single
client without new infrastructure; a shared store (e.g. Redis) is still needed for a
global limit across replicas.
"""

import threading
import time
from collections import OrderedDict, deque

from fastapi import HTTPException, Request, status

from app.core.config import get_settings

DEFAULT_MAX_KEYS = 100_000


class SlidingWindowLimiter:
    """Sliding-window counters for any number of keys, each with its own limit.

    The table is a bounded LRU: once ``max_keys`` is reached the least recently used
    key is evicted, so memory and per-request work stay constant however many distinct
    keys (e.g. client-chosen emails) are submitted.
    """

    def __init__(self, window_seconds: float, max_keys: int = DEFAULT_MAX_KEYS) -> None:
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def check(self, limits: dict[str, int], now: float | None = None) -> float | None:
        """Record one attempt against every key, or none if any key is over its limit.

        ``limits`` maps each key to its maximum attempts per window. Returns the seconds
        to wait when a limit is exceeded, otherwise ``None``.
        """
        instant = time.monotonic() if now is None else now
        with self._lock:
            buckets = {key: self._bucket(key, instant) for key in limits}
            waits = [
                max(hits[0] + self.window_seconds - instant, 0.0)
                for key, hits in buckets.items()
                if len(hits) >= limits[key]
            ]
            if waits:
                return max(waits)
            for hits in buckets.values():
                hits.append(instant)
            while len(self._hits) > self.max_keys:
                self._hits.popitem(last=False)
            return None

    def _bucket(self, key: str, instant: float) -> deque[float]:
        hits = self._hits.get(key)
        if hits is None:
            hits = self._hits[key] = deque()
        else:
            self._hits.move_to_end(key)
        while hits and hits[0] <= instant - self.window_seconds:
            hits.popleft()
        return hits

    def __len__(self) -> int:
        return len(self._hits)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


_limiter: SlidingWindowLimiter | None = None


def get_auth_limiter() -> SlidingWindowLimiter:
    global _limiter
    if _limiter is None:
        _limiter = SlidingWindowLimiter(get_settings().auth_rate_limit_window_seconds)
    return _limiter


def enforce_rate_limit(request: Request, scope: str, subject: str) -> None:
    """Limit attempts per account identifier *and*, separately, per client IP.

    The subject bucket (normalized email) bounds password guessing per account and
    email flooding per address, however many IPs an attacker uses. The IP bucket bounds
    how many accounts or addresses one client can try. Its limit is higher so that
    clients sharing an address (NAT, or a proxy whose forwarded headers are not trusted)
    are not all locked out by one busy user.
    """
    settings = get_settings()
    client = request.client.host if request.client else "unknown"
    retry_after = get_auth_limiter().check(
        {
            f"{scope}:subject:{subject.strip().lower()}": settings.auth_rate_limit_attempts,
            f"{scope}:ip:{client}": settings.auth_rate_limit_ip_attempts,
        }
    )
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many attempts; try again later",
            headers={"Retry-After": str(max(int(retry_after), 1))},
        )
