"""Two-zone readiness (docs/09-HA-READINESS.md): shared rate limits, Redis loss, proxy chain, health checks for
the ALB, the API-only switch and the worker's active/standby lock."""
from __future__ import annotations

import threading
import uuid

import fakeredis
import pytest
import redis as redis_lib
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core import leader
from app.core import redis as shared
from app.core.config import get_settings
from app.core.db import get_engine
from app.core.ratelimit import RateLimiter


@pytest.fixture()
def redis_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "redis_url", "redis://fake:6379/0")
    fake = fakeredis.FakeRedis()
    shared.reset(fake)
    yield fake
    shared.reset()


def test_rate_limit_is_shared_across_nodes(redis_on):
    node_a, node_b = RateLimiter(), RateLimiter()  # two processes / two zones
    key = f"login:{uuid.uuid4()}"
    assert [node_a.allow(key, 3, 60), node_b.allow(key, 3, 60), node_a.allow(key, 3, 60)] == [True] * 3
    assert node_b.allow(key, 3, 60) is False
    assert node_a.allow(key, 3, 60) is False
    # Keys carry the app prefix (the ApsaraDB instance is shared) and expire on their own.
    (k,) = [k.decode() for k in redis_on.keys("*") if key in k.decode()]
    assert k == f"aastar-price:rl:{key}"
    assert 0 < redis_on.ttl(k) <= 61
    # A refused attempt is not counted: the window holds exactly the allowed hits.
    assert redis_on.zcard(k) == 3


class _DeadRedis:
    def pipeline(self, *a, **kw):
        raise redis_lib.ConnectionError("connection refused")

    def ping(self):
        raise redis_lib.ConnectionError("connection refused")


def test_redis_loss_falls_back_to_local_limits(monkeypatch):
    monkeypatch.setattr(get_settings(), "redis_url", "redis://down:6379/0")
    shared.reset(_DeadRedis())
    try:
        lim = RateLimiter()
        key = f"login:{uuid.uuid4()}"
        assert lim.allow(key, 2, 60) and lim.allow(key, 2, 60)   # served by the per-process window
        assert lim.allow(key, 2, 60) is False
        assert shared.client() is None                           # in back-off: no timeout per request
        assert shared.status() == "down"
    finally:
        shared.reset()


def test_login_still_works_when_redis_is_down(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "redis_url", "redis://down:6379/0")
    shared.reset(_DeadRedis())
    try:
        r = client.post("/api/auth/login", json={"email": "admin@test.local", "password": "Adm1n!Passw0rd#"})
        assert r.status_code == 200, r.text
        ready = client.get("/health/ready")
        assert ready.status_code == 200 and ready.json()["redis"] == "down"   # reported, never required
    finally:
        shared.reset()


def test_alb_health_checks(client):
    live = client.get("/health/live")
    assert live.status_code == 200 and live.json()["status"] == "ok"
    ready = client.get("/health/ready")
    assert ready.status_code == 200
    body = ready.json()
    assert body["ok"] is True and body["status"] == "ready" and body["db"] == "ok"
    assert body["redis"] == "off" and body["files"] == "postgres"     # no file store to depend on
    assert client.head("/health/ready").status_code == 200
    assert client.get("/api/health/ready").status_code == 200       # the old paths keep working
    assert client.get("/").status_code == 404                        # nothing but /api and /health


def _app_with(monkeypatch, **overrides):
    from app.main import create_app
    for k, v in overrides.items():
        monkeypatch.setattr(get_settings(), k, v)
    return create_app()


def test_api_docs_switch(monkeypatch):
    with TestClient(_app_with(monkeypatch, api_docs_enabled=False)) as c:
        assert c.get("/api/docs").status_code == 404
        assert c.get("/api/openapi.json").status_code == 404
    with TestClient(_app_with(monkeypatch, api_docs_enabled=True)) as c:
        assert c.get("/api/openapi.json").status_code == 200


def test_backend_api_only_turns_the_docs_off(monkeypatch):
    # BACKEND_API_ONLY=true (the guideline's name) wins over the local/dev default; API_DOCS_ENABLED overrides.
    with TestClient(_app_with(monkeypatch, app_env="sit", api_docs_enabled=None, backend_api_only=True)) as c:
        assert c.get("/api/openapi.json").status_code == 404
    with TestClient(_app_with(monkeypatch, app_env="sit", api_docs_enabled=None, backend_api_only=False)) as c:
        assert c.get("/api/openapi.json").status_code == 200


def _last_failed_login_ip(email: str) -> str | None:
    with get_engine().connect() as c:
        return c.execute(text("SELECT host(ip) FROM ops.audit_logs WHERE action = 'LOGIN_FAILED' "
                              "AND actor_email = :e ORDER BY id DESC LIMIT 1"), {"e": email}).scalar()


def test_trusted_proxies_restore_the_visitor_address(monkeypatch):
    # TestClient connects as "testclient": stands in for the ALB. 172.28.80.0/20 = a FE server's zone.
    app = _app_with(monkeypatch, trusted_proxies="testclient, 172.28.80.0/20")
    email = f"nobody-{uuid.uuid4().hex[:8]}@test.local"
    with TestClient(app, base_url="http://testserver") as c:
        c.headers["Origin"] = "http://testserver"
        # visitor -> FE nginx (172.28.80.50, appended by the ALB) -> ALB -> BE
        c.post("/api/auth/login", json={"email": email, "password": "x" * 12},
               headers={"X-Forwarded-For": "10.20.30.40, 172.28.80.50"})
    assert _last_failed_login_ip(email) == "10.20.30.40"


def test_untrusted_peer_cannot_spoof_its_address(monkeypatch):
    app = _app_with(monkeypatch, trusted_proxies="172.28.80.0/20")   # the TestClient peer is NOT trusted
    email = f"nobody-{uuid.uuid4().hex[:8]}@test.local"
    with TestClient(app, base_url="http://testserver") as c:
        c.headers["Origin"] = "http://testserver"
        c.post("/api/auth/login", json={"email": email, "password": "x" * 12},
               headers={"X-Forwarded-For": "10.20.30.40"})
    assert _last_failed_login_ip(email) != "10.20.30.40"


TEST_KEY = 42_999  # not the production key, so a worker running against this database is never disturbed


def test_only_one_worker_is_active():
    a = leader.try_acquire(TEST_KEY)
    assert a is not None
    try:
        assert leader.try_acquire(TEST_KEY) is None          # the second node stays standby
        assert leader.alive(a)
        with get_engine().connect() as c:                     # visible to ha-check
            names = c.execute(text("SELECT application_name FROM pg_stat_activity "
                                   "WHERE pid <> pg_backend_pid() AND application_name = :n"),
                              {"n": leader.APPLICATION_NAME}).scalars().all()
        assert names
    finally:
        leader.release(a)
    b = leader.try_acquire(TEST_KEY)                          # released: the standby takes over
    assert b is not None
    leader.release(b)


def test_standby_takes_over_when_the_active_session_ends():
    a = leader.try_acquire(TEST_KEY)
    assert a is not None
    got: list = []
    stop = threading.Event()
    t = threading.Thread(target=lambda: got.append(leader.acquire(stop, 0.2, TEST_KEY)))
    t.start()
    t.join(0.6)
    assert t.is_alive() and not got                           # waiting as standby
    a.close()                                                 # the active node's session ends (node lost)
    t.join(5)
    assert got and got[0] is not None
    assert not leader.alive(a)
    leader.release(got[0])


def test_ha_check_wants_exactly_one_active_worker(capsys):
    from app import hacheck
    assert hacheck.run() == 1                                 # no worker holds the leader lock
    assert "active workers (leader lock holders): 0" in capsys.readouterr().out
    a = leader.try_acquire()                                  # the production key, as the worker takes it
    try:
        assert hacheck.run() == 0, capsys.readouterr().out
    finally:
        leader.release(a)


def test_pilot_local_password(client, monkeypatch):
    from app.cli import set_local_password
    from app.core.db import session_scope
    from app.models import Role, User
    email = f"hub-user-{uuid.uuid4().hex[:8]}@test.local"
    with session_scope() as db:
        role = db.query(Role).filter(Role.code == "viewer").one()
        db.add(User(email=email, display_name="Hub user", role_id=role.id, auth_provider="sso"))
    monkeypatch.setenv("PILOT_PASSWORD", "Pil0t!Tester#2026")
    monkeypatch.setattr(get_settings(), "sso_enabled", True)
    assert set_local_password(email) == 2                      # refused on a real (SSO) deployment
    monkeypatch.setattr(get_settings(), "sso_enabled", False)
    assert set_local_password(email) == 0
    r = client.post("/api/auth/login", json={"email": email, "password": "Pil0t!Tester#2026"})
    assert r.status_code == 200, r.text


def test_standby_stops_cleanly_on_sigterm():
    a = leader.try_acquire(TEST_KEY)
    try:
        stop = threading.Event()
        stop.set()
        assert leader.acquire(stop, 0.1, TEST_KEY) is None
    finally:
        leader.release(a)


class _FakeScheduler:
    def __init__(self) -> None:
        self.stopped = False

    def shutdown(self, wait: bool = False) -> None:
        self.stopped = True


def _wait(cond, seconds: float = 8.0) -> bool:
    import time
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


def test_killed_leader_session_steps_back_to_standby_without_restart():
    """Guideline test T6: pg_terminate_backend on the worker's sessions - the container stays up (no exit, no
    restart), the idle leader's scheduler stops, and it becomes active again once it re-takes the lock."""
    from app import worker
    started: list[_FakeScheduler] = []

    def start():
        started.append(_FakeScheduler())
        return started[-1]

    stop = threading.Event()
    t = threading.Thread(target=worker.serve, args=(stop, 0.2, start), kwargs={"watchdog_seconds": 0.2, "key": TEST_KEY})
    t.start()
    try:
        assert _wait(lambda: len(started) == 1)
        with get_engine().connect() as c:
            killed = c.execute(text(
                "SELECT count(pg_terminate_backend(pid)) FROM pg_locks WHERE locktype = 'advisory' AND granted "
                "AND classid = 0 AND objid = :k"), {"k": TEST_KEY}).scalar()
        assert killed == 1
        assert _wait(lambda: len(started) == 2)               # re-took the lock in the same process
        assert started[0].stopped and not started[1].stopped  # the old scheduler stopped first
        assert t.is_alive()                                   # no exit, so Docker restarts nothing
    finally:
        stop.set()
        t.join(5)
    assert not t.is_alive() and started[-1].stopped           # SIGTERM still stops cleanly
