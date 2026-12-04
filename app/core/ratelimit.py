"""
In-process rate limiting and login lockout (S6, S11).

Per-process state is fine for the single-worker deployment. If the backend is
ever scaled out, move these counters to Redis/Postgres so the limits are shared.
"""

import time
from collections import deque
from typing import Deque, Dict, Optional, Tuple

from fastapi import HTTPException, Request, status

from config import settings


class SlidingWindowLimiter:
    """Allow at most `limit` events per `window` seconds per key."""

    def __init__(self, limit: int, window: float, max_keys: int = 10_000):
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self._events: Dict[str, Deque[float]] = {}

    def hit(self, key: str) -> bool:
        """Record an event; return False if the key is over the limit."""
        now = time.monotonic()
        q = self._events.get(key)
        if q is None:
            if len(self._events) >= self.max_keys:
                self._evict(now)
            q = self._events[key] = deque()
        while q and now - q[0] > self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True

    def _evict(self, now: float) -> None:
        stale = [k for k, q in self._events.items() if not q or now - q[-1] > self.window]
        for k in stale:
            del self._events[k]
        if len(self._events) >= self.max_keys:  # still full: drop the oldest half
            for k in list(self._events)[: self.max_keys // 2]:
                del self._events[k]


class LoginGuard:
    """Exponential lockout after repeated failures for a (username) or (ip) key."""

    def __init__(self, max_failures: int, base_lockout: int):
        self.max_failures = max_failures
        self.base_lockout = base_lockout
        self._state: Dict[str, Tuple[int, float]] = {}  # key -> (failures, locked_until)

    def check(self, *keys: str) -> None:
        now = time.monotonic()
        for key in keys:
            failures, until = self._state.get(key, (0, 0.0))
            if until > now:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many failed attempts. Try again later.",
                    headers={"Retry-After": str(int(until - now) + 1)},
                )

    def failure(self, *keys: str) -> None:
        now = time.monotonic()
        for key in keys:
            failures, _ = self._state.get(key, (0, 0.0))
            failures += 1
            until = 0.0
            if failures >= self.max_failures:
                # 5 min, 10 min, 20 min ... capped at 24 h
                exponent = failures - self.max_failures
                until = now + min(self.base_lockout * (2 ** exponent), 86_400)
            self._state[key] = (failures, until)
        if len(self._state) > 20_000:
            self._state = {k: v for k, v in self._state.items() if v[1] > now}

    def success(self, *keys: str) -> None:
        for key in keys:
            self._state.pop(key, None)


login_guard = LoginGuard(settings.LOGIN_MAX_FAILURES, settings.LOGIN_LOCKOUT_SECONDS)
otp_guard = LoginGuard(5, 300)
public_limiter = SlidingWindowLimiter(limit=120, window=60)
device_limiter = SlidingWindowLimiter(limit=600, window=60)


def client_ip(request: Request) -> Optional[str]:
    """Client IP. Run uvicorn with --proxy-headers --forwarded-allow-ips so this is the
    real client behind Railway's proxy rather than the proxy itself (S11, O2)."""
    return request.client.host if request.client else None


def enforce(limiter: SlidingWindowLimiter, key: str) -> None:
    if not limiter.hit(key):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Rate limit exceeded")
