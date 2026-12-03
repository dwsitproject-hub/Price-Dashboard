"""Active/standby election for the pipeline worker (docs/09-HA-READINESS.md, rule R5 / decision D4).

One worker container runs on each BE node. The one that holds a session-level PostgreSQL advisory lock is
the active scheduler; the other polls for the lock and takes over when the active one's database session ends
(container stopped, node lost, database failover). Each job also keeps its own lock (pipeline 42001,
intel jobs 42002), so even a short overlap during a failover never runs a job twice.

The lock lives on a dedicated, unpooled connection: it never occupies the API's pool and is never handed back
to a pool while it holds the lock.
"""
from __future__ import annotations

import logging
import threading

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings

logger = logging.getLogger("app.leader")

WORKER_LEADER_KEY = 42_000
APPLICATION_NAME = "aastar-worker-leader"  # visible in pg_stat_activity; ha-check looks for it

_engine: Engine | None = None


def _lock_engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = create_engine(get_settings().database_url, poolclass=NullPool,
                                connect_args={"application_name": APPLICATION_NAME})
    return _engine


def try_acquire(key: int = WORKER_LEADER_KEY) -> Connection | None:
    """One attempt: the connection holding the lock, or None (held elsewhere, or the database is unreachable)."""
    conn = None
    try:
        conn = _lock_engine().connect().execution_options(isolation_level="AUTOCOMMIT")
        if conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key}).scalar():
            return conn
    except Exception as exc:  # noqa: BLE001 - database down: stay standby and retry
        logger.warning("leader lock attempt failed: %s: %s", type(exc).__name__, exc)
    if conn is not None:
        conn.close()
    return None


def acquire(stop: threading.Event, poll_seconds: float, key: int = WORKER_LEADER_KEY) -> Connection | None:
    """Block until this process holds the lock (returns its connection) or `stop` is set (returns None)."""
    announced = False
    while True:
        conn = try_acquire(key)
        if conn is not None:
            return conn
        if not announced:
            logger.info("standby: another worker is active - checking every %s s", poll_seconds)
            announced = True
        if stop.wait(poll_seconds):
            return None


def alive(conn: Connection) -> bool:
    """True while the session that holds the lock is still connected (it drops on a database failover)."""
    try:
        conn.execute(text("SELECT 1"))
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("leader lock session lost: %s: %s", type(exc).__name__, exc)
        return False


def release(conn: Connection, key: int = WORKER_LEADER_KEY) -> None:
    try:
        conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
    except Exception:  # noqa: BLE001 - closing the session releases it anyway
        pass
    finally:
        conn.close()
