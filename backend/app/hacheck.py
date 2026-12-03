"""Two-zone readiness checks, run inside the app image on a BE node (docs/09-HA-READINESS.md).

    docker compose ... run --rm --no-deps api python -m app.cli ha-check

Read-only except for one rate-limit key in Redis (expires in seconds). Every line is OK / WARN / FAIL;
the exit code is 1 when any check FAILs. Run it on both nodes after a release and keep the output.
"""
from __future__ import annotations

import socket
import uuid
from urllib.parse import urlparse

from sqlalchemy import text

from app.core import leader
from app.core import redis as shared
from app.core.config import get_settings
from app.core.db import get_engine
from app.core.ratelimit import RateLimiter

_PLACEHOLDERS = ("FILL_", "change-me", "changeme", "example")


class Report:
    def __init__(self) -> None:
        self.failed = 0

    def line(self, level: str, msg: str) -> None:
        if level == "FAIL":
            self.failed += 1
        print(f"{level:<5} {msg}", flush=True)


def run() -> int:
    s = get_settings()
    r = Report()
    print(f"== AASTAR Price ha-check (env={s.app_env}, host={socket.gethostname()})")

    # -- settings --------------------------------------------------------------------------------------
    for name in ("app_secret_key", "app_encryption_key"):
        bad = any(p.lower() in getattr(s, name).lower() for p in _PLACEHOLDERS)
        r.line("FAIL" if bad else "OK",
               f"{name.upper()} is {'a placeholder' if bad else 'set'} (must be identical on every node)")
    r.line("OK" if s.trusted_proxy_list else "WARN",
           f"TRUSTED_PROXIES = {s.trusted_proxies or '(empty: behind the ALB every visitor would share one address)'}")
    r.line("OK" if not s.docs_enabled else "WARN", f"API docs {'off' if not s.docs_enabled else 'ON (/api/docs)'}")
    if s.is_https is False and s.app_env == "prod":
        r.line("WARN", f"APP_BASE_URL is plain HTTP ({s.app_base_url}) - fine until the WAF/ALB ends TLS")

    # -- database --------------------------------------------------------------------------------------
    try:
        with get_engine().connect() as c:
            ssl = c.execute(text("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()")).scalar()
            r.line("OK" if ssl else "WARN", f"database TLS {'on' if ssl else 'OFF (add sslmode=require/verify-full)'}")
            host = urlparse(s.database_url.replace("postgresql+psycopg", "postgresql")).hostname or ""
            is_ip = host.replace(".", "").isdigit()
            r.line("WARN" if is_ip else "OK", f"database host {host} {'is an IP - use the RDS hostname' if is_ip else ''}".rstrip())

            from app.api.routes.health import expected_revision
            rev = c.execute(text("SELECT version_num FROM public.alembic_version")).scalar()
            r.line("OK" if rev == expected_revision() else "FAIL", f"schema revision {rev} (code expects {expected_revision()})")

            user = c.execute(text("SELECT current_user")).scalar()
            limit = c.execute(text("SELECT rolconnlimit FROM pg_roles WHERE rolname = current_user")).scalar()
            used = c.execute(text("SELECT count(*) FROM pg_stat_activity WHERE usename = current_user")).scalar()
            max_conn = c.execute(text("SHOW max_connections")).scalar()
            per_api = (s.db_pool_size + s.db_max_overflow)
            r.line("INFO", f"connections of {user}: {used} in use, role limit {limit if limit >= 0 else 'none'}, "
                           f"server max_connections {max_conn}; this container may open up to {per_api} per "
                           f"process (x WEB_CONCURRENCY for an API container)")
            if limit is not None and limit >= 0 and used >= int(limit * 0.8):
                r.line("WARN", f"{used} of the role's {limit} connections in use - check the budget table")

            leaders = c.execute(text(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted "
                "AND classid = 0 AND objid = :k"), {"k": leader.WORKER_LEADER_KEY}).scalar()
            standby = c.execute(text("SELECT count(*) FROM pg_stat_activity WHERE application_name = :n"),
                                {"n": leader.APPLICATION_NAME}).scalar()
            r.line("OK" if leaders == 1 else "FAIL",
                   f"active workers (leader lock holders): {leaders} - expected exactly 1")
            r.line("INFO", f"worker leader-lock sessions (active + standby attempts): {standby}")
            dup = c.execute(text(
                "SELECT count(*) FROM (SELECT kind FROM ops.pipeline_runs WHERE trigger = 'schedule' "
                "AND queued_at > now() - interval '7 days' GROUP BY kind, date_trunc('minute', queued_at) "
                "HAVING count(*) > 1) d")).scalar()
            r.line("OK" if not dup else "FAIL", f"scheduled pipeline runs queued twice in the last 7 days: {dup}")
    except Exception as exc:  # noqa: BLE001
        r.line("FAIL", f"database: {type(exc).__name__}: {exc}")

    # -- redis -----------------------------------------------------------------------------------------
    st = shared.status()
    if st == "off":
        r.line("WARN", "REDIS_URL empty: rate limits are per process (fine on one node, too loose on two)")
    elif st == "down":
        r.line("FAIL", "Redis configured but unreachable (the app falls back to per-process limits)")
    else:
        lim = RateLimiter()
        k = f"ha-check:{uuid.uuid4().hex}"
        ok = lim.allow(k, 1, 5) and not lim.allow(k, 1, 5)
        r.line("OK" if ok else "FAIL", f"Redis reachable; shared rate-limit window {'works' if ok else 'BROKEN'} "
                                       f"(prefix {s.redis_key_prefix!r})")

    # -- DWS Hub by name -------------------------------------------------------------------------------
    if s.sso_enabled:
        hub = urlparse(s.hub_issuer).hostname or ""
        try:
            addr = socket.gethostbyname(hub)
            r.line("OK", f"Hub {hub} resolves to {addr} (by DNS, no pinned address)")
        except OSError:
            r.line("FAIL", f"Hub {hub} does not resolve - internal DNS needed (no extra_hosts in the HA layout)")
    else:
        r.line("INFO", "SSO off (pilot: local sign-in)")

    print(f"== {'FAILED' if r.failed else 'passed'} ({r.failed} failure(s))")
    return 1 if r.failed else 0
