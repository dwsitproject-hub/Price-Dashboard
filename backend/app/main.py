"""FastAPI application factory."""
from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.api.routes import admin, auth, health, intel, market, sheets
from app.core.config import APP_VERSION, get_settings
from app.core.crypto import random_token
from app.core.db import get_engine
from app.core.errors import install_error_handlers
from app.core.logging import configure_logging, log_event, request_id_var, user_id_var

logger = logging.getLogger("app.http")
MAX_BODY = 1_000_000
# Upload endpoints take larger bodies; each route still enforces its own limit on what it reads.
UPLOAD_LIMITS = {"/api/intel/news/documents": None, "/api/intel/snd/sources": 21_000_000,
                 "/api/intel/atlas": 5_000_000, "/api/admin/sheets/upload": 32_000_000}


def _body_limit(path: str) -> int:
    if path in UPLOAD_LIMITS:
        return UPLOAD_LIMITS[path] or (get_settings().document_max_mb + 1) * 1024 * 1024
    return MAX_BODY


def _hub_origin() -> str:
    u = urlparse(get_settings().hub_issuer)
    return f"{u.scheme}://{u.netloc}" if u.scheme and u.netloc else ""


class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        rid = request.headers.get("x-request-id")
        if not rid or len(rid) > 64 or not rid.replace("-", "").isalnum():
            rid = random_token(12)
        request_id_var.set(rid)
        user_id_var.set(None)
        cl = request.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > _body_limit(request.url.path):
            return JSONResponse(status_code=413, content={"error": {"code": "payload_too_large",
                                                                     "message": "Request body too large.",
                                                                     "request_id": rid}})
        start = time.perf_counter()
        response = await call_next(request)
        ms = round((time.perf_counter() - start) * 1000, 1)
        response.headers["X-Request-ID"] = rid
        self._security_headers(response, request)
        log_event(logger, logging.INFO, "request", method=request.method, path=request.url.path,
                  status=response.status_code, ms=ms)
        return response

    @staticmethod
    def _security_headers(response, request: Request) -> None:
        s = get_settings()
        hub = _hub_origin()
        h = response.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
        if request.url.path.startswith("/api/"):
            h.setdefault("Cache-Control", "no-store")
            h.setdefault("Content-Security-Policy",
                         f"default-src 'none'; frame-ancestors 'none'; form-action 'self' {hub}".strip())
        if s.is_https:
            h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    # Graceful stop (SIGTERM): Gunicorn has stopped accepting connections and finished the in-flight requests
    # (--graceful-timeout); hand the database connections back instead of leaving them to time out on RDS.
    get_engine().dispose()


def create_app() -> FastAPI:
    s = get_settings()
    configure_logging(s.log_level)
    docs = "/api/docs" if s.docs_enabled else None
    app = FastAPI(title="AASTAR Price Dashboard API", version=APP_VERSION, docs_url=docs, redoc_url=None,
                  openapi_url="/api/openapi.json" if docs else None, lifespan=lifespan)
    app.add_middleware(RequestContextMiddleware)
    if s.trusted_proxy_list:
        # Added last = runs first, so the request id, audit log and rate limits all see the visitor's address.
        # Walks X-Forwarded-For from the right and takes the first address that is not a trusted hop.
        app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=s.trusted_proxy_list)
    install_error_handlers(app)
    for r in (health.router, auth.router, market.router, intel.router, admin.router, sheets.router,
              sheets.admin_router):
        app.include_router(r, prefix="/api")
    app.include_router(health.root_router)  # /health/live, /health/ready for the ALB
    logger.info("AASTAR API %s starting (env=%s, sso=%s, lseg=%s, redis=%s, trusted_proxies=%s)", APP_VERSION,
                s.app_env, s.sso_configured, s.lseg_configured, "on" if s.redis_url else "off",
                len(s.trusted_proxy_list))
    return app


app = create_app()
