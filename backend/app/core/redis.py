"""Optional Redis connection (ApsaraDB for Redis in the two-zone setup, docs/09-HA-READINESS.md).

Redis is a cache here, never a store of record: today it only holds the shared rate-limit windows. Sessions,
OIDC state, lockouts, jobs and files stay in PostgreSQL, so an empty or failed-over Redis logs nobody out and
loses nothing. Every caller must work when `client()` returns None:

- REDIS_URL empty                      -> None (single-server behaviour)
- Redis failed in the last few seconds -> None, with an exponential back-off (1 s doubling to 60 s) so a dead
                                          Redis costs one timeout per back-off period, not one per request.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

from app.core.config import get_settings

logger = logging.getLogger("app.redis")

_client: Any = None
_lock = threading.Lock()
_down_until = 0.0
_backoff = 0.0


def client() -> Any:
    """The shared Redis client, or None when Redis is not configured or is in back-off after a failure."""
    global _client
    s = get_settings()
    if not s.redis_url or time.monotonic() < _down_until:
        return None
    if _client is None:
        with _lock:
            if _client is None:
                import redis

                kwargs: dict[str, Any] = {
                    "socket_timeout": s.redis_timeout_seconds,
                    "socket_connect_timeout": s.redis_timeout_seconds,
                    "health_check_interval": 30,
                    "client_name": "aastar-price",
                }
                if s.redis_password:
                    kwargs["password"] = s.redis_password
                _client = redis.Redis.from_url(s.redis_url, **kwargs)
    return _client


def key(*parts: str) -> str:
    """Every key carries the app prefix: the ApsaraDB instance is shared by several applications."""
    return get_settings().redis_key_prefix + ":".join(parts)


def mark_down(exc: BaseException) -> None:
    global _down_until, _backoff
    _backoff = min(60.0, max(1.0, _backoff * 2))
    _down_until = time.monotonic() + _backoff
    logger.warning("redis unavailable (%s: %s) - per-process fallback for %.0f s", type(exc).__name__, exc, _backoff)


def mark_up() -> None:
    global _backoff
    if _backoff:
        logger.info("redis reachable again")
        _backoff = 0.0


def errors() -> tuple[type[BaseException], ...]:
    """Exceptions that mean "Redis is not usable right now" (connection, timeout, auth, read-only replica)."""
    import redis

    return (redis.RedisError, OSError)


def status() -> str:
    """'off' (not configured), 'ok', or 'down' - for the readiness body and ha-check. Never raises."""
    if not get_settings().redis_url:
        return "off"
    c = client()
    if c is None:
        return "down"
    try:
        c.ping()
        mark_up()
        return "ok"
    except errors() as exc:
        mark_down(exc)
        return "down"


def reset(new_client: Any = None) -> None:
    """Tests: install a client (e.g. fakeredis) or clear the cached one and the back-off."""
    global _client, _down_until, _backoff
    _client, _down_until, _backoff = new_client, 0.0, 0.0
