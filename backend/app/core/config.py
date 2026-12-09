"""Application settings, loaded from environment variables (and backend/.env locally)."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]

APP_VERSION = "2.0.0"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    # ── App ──────────────────────────────────────────────────────────────────
    app_env: str = "local"                       # local | sit | uat | prod
    app_base_url: str = "http://localhost:5181"  # public origin (frontend)
    app_allowed_origins: str = "http://localhost:5181"
    app_secret_key: str = Field(min_length=32)
    app_encryption_key: str                      # Fernet key (urlsafe base64, 32 bytes)
    app_release: str = "dev"
    log_level: str = "INFO"
    cookie_secure: bool | None = None            # default: true when APP_BASE_URL is https://

    # ── Database ─────────────────────────────────────────────────────────────
    database_url: str
    migration_database_url: str | None = None
    # Connections per process = pool + overflow. API workers x (4+2) + worker 6 must stay under the aastar_app
    # role's CONNECTION LIMIT 40 (2 workers: 18).
    db_pool_size: int = 4
    db_max_overflow: int = 2

    # ── Auth ─────────────────────────────────────────────────────────────────
    auth_local_enabled: bool = True
    session_idle_minutes: int = 30
    session_absolute_hours: int = 12
    login_max_failures: int = 5
    login_lockout_minutes: int = 15
    login_rate_per_minute: int = 10

    bootstrap_admin_email: str | None = None
    bootstrap_admin_password: str | None = None
    bootstrap_admin_name: str = "System Administrator"

    # ── DWS Hub SSO (OIDC) ───────────────────────────────────────────────────
    sso_enabled: bool = False
    sso_label: str = "Sign in with Downstream Hub"
    hub_issuer: str = "http://localhost:4000"
    hub_client_id: str = ""
    hub_redirect_uri: str = "http://localhost:5181/api/auth/sso/callback"
    sso_auto_provision: bool = False
    sso_default_role: str = "viewer"
    sso_http_timeout_seconds: float = 10.0

    # ── LSEG DataScope ───────────────────────────────────────────────────────
    lseg_username: str = ""
    lseg_password: str = ""
    lseg_base_url: str = "https://selectapi.datascope.lseg.com/RestApi/v1"
    lseg_lookback_days: int = 7
    lseg_history_start: str = "2015-01-01"
    lseg_ric_chunk: int = 100

    # ── Pipeline ─────────────────────────────────────────────────────────────
    pipeline_cron: str = "0 8 * * mon-fri"
    pipeline_tz: str = "Asia/Jakarta"
    demo_start_date: str = "2017-01-02"
    # Synthetic prices are refused when APP_ENV=prod (missing LSEG credentials fail the run instead), unless a
    # production-like QA copy explicitly allows them.
    allow_demo_data: bool = False

    # ── Claude API (AI narrative, News extraction, event Calendar) ───────────
    anthropic_api_key: str = ""
    claude_model: str = "claude-opus-5-5"
    claude_fallbacks: bool = True          # server-side refusal fallback (beta server-side-fallback-2026-07-01)

    # ── Intelligence sections ────────────────────────────────────────────────
    cftc_cron: str = "0 7 * * sat"          # CFTC publishes Friday 15:30 ET = Saturday ~03:30 WIB
    cftc_history_years: int = 3
    calendar_cron: str = "45 7 * * mon-fri"
    document_max_mb: int = 30

    # ── Google Sheet sources (docs/07-SHEET-SOURCES.md) ───────────────────────
    sheets_cron: str = "30 8 * * mon-fri"   # after the 08:00 LSEG pipeline; also queued after every pipeline run
    google_service_account_file: str = ""   # optional key file path; the admin page can store the key instead

    # -- High availability: two BE nodes behind the ALB (docs/09-HA-READINESS.md) --------------------------
    # Every default below is the single-server behaviour; the HA env sets them.
    # Shared rate limits. Empty = per-process limits (correct on one node only). redis:// or rediss://
    # (TLS; add ?ssl_ca_certs=/path/ca.pem for a private CA). Redis is a cache: when it is unreachable the
    # limits fall back to per-process ones and nothing else changes.
    redis_url: str = ""
    redis_password: str = ""               # kept out of the URL so special characters need no escaping
    redis_key_prefix: str = "aastar-price:"
    redis_timeout_seconds: float = 0.5
    # Addresses / CIDRs whose X-Forwarded-For is believed (the ALB's vSwitch ranges, the FE servers).
    # Gunicorn's FORWARDED_ALLOW_IPS takes single IPs only, but ALB connections come from a pool of addresses.
    # Empty = only FORWARDED_ALLOW_IPS applies (today's behaviour).
    trusted_proxies: str = ""
    # The BE exposes /api and the health checks only (rule R3). BACKEND_API_ONLY=true is the guideline's name
    # for it (as in PM Tool) and turns the OpenAPI / Swagger UI off; API_DOCS_ENABLED sets the docs explicitly.
    # Default: docs on for local/dev/sit.
    backend_api_only: bool = False
    api_docs_enabled: bool | None = None
    # Worker active/standby: the worker that holds the leader lock schedules; another one waits and checks
    # every N seconds, taking over when the leader's database session ends.
    worker_standby_poll_seconds: int = 15

    @field_validator("app_env")
    @classmethod
    def _env(cls, v: str) -> str:
        v = v.lower()
        if v not in {"local", "dev", "sit", "uat", "prod"}:
            raise ValueError("APP_ENV must be local|dev|sit|uat|prod")
        return v

    @property
    def is_local(self) -> bool:
        return self.app_env in {"local", "dev"}

    @property
    def is_https(self) -> bool:
        return self.app_base_url.lower().startswith("https://")

    @property
    def secure_cookies(self) -> bool:
        # Browsers drop Secure cookies on plain-HTTP origins (the staging Hub and apps are HTTP).
        return self.is_https if self.cookie_secure is None else self.cookie_secure

    @property
    def allowed_origins(self) -> set[str]:
        return {o.strip().rstrip("/") for o in self.app_allowed_origins.split(",") if o.strip()}

    @property
    def docs_enabled(self) -> bool:
        if self.api_docs_enabled is not None:
            return self.api_docs_enabled
        return not self.backend_api_only and self.app_env in ("local", "dev", "sit")

    @property
    def trusted_proxy_list(self) -> list[str]:
        return [p.strip() for p in self.trusted_proxies.split(",") if p.strip()]

    @property
    def demo_allowed(self) -> bool:
        return self.app_env != "prod" or self.allow_demo_data

    @property
    def lseg_configured(self) -> bool:
        return bool(self.lseg_username and self.lseg_password)

    @property
    def claude_configured(self) -> bool:
        return bool(self.anthropic_api_key)

    @property
    def sso_configured(self) -> bool:
        return self.sso_enabled and bool(self.hub_client_id and self.hub_issuer and self.hub_redirect_uri)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
