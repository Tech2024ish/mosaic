"""In-process sliding-window rate limiting for credential endpoints.

Limits are per worker process. That bounds brute force and email-flooding from a single
client without new infrastructure; a shared store (e.g. Redis) is still needed for a
global limit across replicas.
"""

import threading
import time
from collections import deque

from fastapi import HTTPException, Request, status

from app.core.config import get_settings


class SlidingWindowLimiter:
    def __init__(self, max_attempts: int, window_seconds: float) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str, now: float | None = None) -> float | None:
        """Record an attempt; return seconds to wait when the limit is exceeded."""
        instant = time.monotonic() if now is None else now
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= instant - self.window_seconds:
                hits.popleft()
            if len(hits) >= self.max_attempts:
                return max(hits[0] + self.window_seconds - instant, 0.0)
            hits.append(instant)
            if len(self._hits) > 10_000:
                self._prune(instant)
            return None

    def _prune(self, instant: float) -> None:
        for key in [
            k for k, v in self._hits.items() if not v or v[-1] <= instant - self.window_seconds
        ]:
            del self._hits[key]

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


_limiter: SlidingWindowLimiter | None = None


def get_auth_limiter() -> SlidingWindowLimiter:
    global _limiter
    if _limiter is None:
        settings = get_settings()
        _limiter = SlidingWindowLimiter(
            settings.auth_rate_limit_attempts, settings.auth_rate_limit_window_seconds
        )
    return _limiter


def enforce_rate_limit(request: Request, scope: str, subject: str) -> None:
    """Limit attempts per client IP *and* account identifier.

    Keying on the subject (normalized email) bounds password guessing per account and
    email flooding per address. Including it also means that when the API sits behind a
    proxy whose forwarded headers are not trusted (all clients share the proxy's IP),
    one busy IP cannot lock every user out of signing in.
    """
    client = request.client.host if request.client else "unknown"
    retry_after = get_auth_limiter().check(f"{scope}:{client}:{subject.strip().lower()}")
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many attempts; try again later",
            headers={"Retry-After": str(max(int(retry_after), 1))},
        )
