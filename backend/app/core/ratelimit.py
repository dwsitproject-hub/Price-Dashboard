"""Sliding-window rate limiter: shared across nodes through Redis, per-process as the fallback.

With two BE nodes behind the ALB (and several Gunicorn workers per node) per-process windows multiply every
limit by the number of processes, so the sign-in limit stops meaning anything. When REDIS_URL is set the
window lives in Redis (one sorted set per key, under the app's key prefix) and every process sees the same
count. When Redis is not configured, or is unreachable, the per-process window is used - the limits get
looser for a while, but sign-in and the API keep working (rule R6: Redis is a cache, never a dependency).
"""
from __future__ import annotations

import secrets
import threading
import time
from collections import defaultdict, deque

from app.core import redis as shared


class _LocalLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str, limit: int, window_seconds: float) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] > window_seconds:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            if len(self._hits) > 50_000:  # bound memory under abuse
                for k in list(self._hits)[:10_000]:
                    if not self._hits[k]:
                        del self._hits[k]
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


def _redis_allow(r, key: str, limit: int, window_seconds: float) -> bool:
    k = shared.key("rl", key)
    now = time.time()  # wall clock: shared by every node (NTP), unlike time.monotonic()
    member = f"{now:.6f}:{secrets.token_hex(4)}"
    p = r.pipeline(transaction=True)
    p.zremrangebyscore(k, 0, now - window_seconds)
    p.zadd(k, {member: now})
    p.zcard(k)
    p.expire(k, int(window_seconds) + 1)
    _, _, count, _ = p.execute()
    if count > limit:
        r.zrem(k, member)  # a refused attempt does not extend the window (same as the per-process limiter)
        return False
    return True


class RateLimiter:
    def __init__(self) -> None:
        self._local = _LocalLimiter()

    def allow(self, key: str, limit: int, window_seconds: float) -> bool:
        r = shared.client()
        if r is not None:
            try:
                ok = _redis_allow(r, key, limit, window_seconds)
                shared.mark_up()
                return ok
            except shared.errors() as exc:
                shared.mark_down(exc)
        return self._local.allow(key, limit, window_seconds)

    def reset(self) -> None:
        self._local.reset()


limiter = RateLimiter()
