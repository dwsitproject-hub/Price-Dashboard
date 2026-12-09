"""/api/health — liveness and readiness (PRD AVL-04)."""
from __future__ import annotations

from functools import lru_cache

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.core import redis
from app.core.config import APP_VERSION, BACKEND_DIR
from app.core.db import get_engine

router = APIRouter(prefix="/health", tags=["health"])


@lru_cache(maxsize=1)
def expected_revision() -> str:
    """The head of the migrations shipped with this code: ready only once the database is migrated to it."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    return ScriptDirectory.from_config(cfg).get_current_head()


@router.get("")
def liveness() -> dict:
    return {"status": "ok", "version": APP_VERSION}


@router.get("/ready")
def readiness():
    # Redis is reported, never required: an empty or failed-over Redis must not take the node out (rule R6).
    # This app keeps no files outside PostgreSQL, so there is no file store to check.
    try:
        with get_engine().connect() as c:
            rev = c.execute(text("SELECT version_num FROM public.alembic_version")).scalar()
        ok = rev == expected_revision()
        # "files": "postgres" - uploads live in the database, so there is no Synology mount to depend on.
        return JSONResponse(status_code=200 if ok else 503,
                            content={"ok": ok, "status": "ready" if ok else "migrations_pending", "db": "ok",
                                     "files": "postgres", "redis": redis.status(), "revision": rev})
    except Exception:
        return JSONResponse(status_code=503, content={"ok": False, "status": "unavailable", "db": "error"})


# The ALB's health checks (docs/09-HA-READINESS.md): the internal listener probes the BE port directly at
# /health/ready; /health/live is the process check. Same handlers as /api/health and /api/health/ready.
root_router = APIRouter(tags=["health"])
root_router.add_api_route("/health/live", liveness, methods=["GET", "HEAD"], include_in_schema=False)
root_router.add_api_route("/health/ready", readiness, methods=["GET", "HEAD"], include_in_schema=False)
