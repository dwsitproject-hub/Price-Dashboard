"""Pipeline worker process: cron schedule + queued manual runs + housekeeping (TD §6, ADR-6).

    python -m app.worker
"""
from __future__ import annotations

import functools
import logging
import os
import signal
import threading

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import text

from app.core import leader
from app.core.config import get_settings
from app.core.db import SessionLocal, get_engine
from app.core.logging import configure_logging
from app.intel import jobs as intel_jobs
from app.pipeline import runner
from app.services import sso

logger = logging.getLogger("app.worker")


def scheduled_run() -> None:
    rid = runner.enqueue("incremental", "schedule")
    logger.info("scheduled run queued: %s", rid)
    drain_queue()


def drain_queue() -> None:
    while (rid := runner.next_queued()) is not None:
        status = runner.execute(rid)
        if status == "skipped":
            break
        if status in ("succeeded", "partial"):
            # Waste/Bio joins LSEG legs (FCPO, gasoil, FX, Arg soyoil): recompute the sheets on fresh prices.
            intel_jobs.enqueue("sheet_refresh", trigger="schedule")


def housekeeping() -> None:
    # Separate transactions: a slow run purge must never roll back the session purge (statement_timeout 120 s).
    with get_engine().begin() as c:
        n = c.execute(text("DELETE FROM iam.sessions WHERE expires_at < now() - interval '7 days'")).rowcount
    with get_engine().begin() as c:
        # Runs that still label stored prices are kept: deleting them would rewrite those price rows (SET NULL).
        c.execute(text("DELETE FROM ops.pipeline_runs r WHERE r.queued_at < now() - interval '400 days' "
                       "AND NOT EXISTS (SELECT 1 FROM market.price_daily p WHERE p.run_id = r.id)"))
    db = SessionLocal()
    m = sso.purge_expired_states(db)
    db.close()
    logger.info("housekeeping: %s sessions, %s oidc states purged", n, m)


def bootstrap_data_if_empty() -> None:
    with get_engine().connect() as c:
        has_prices = c.execute(text("SELECT EXISTS (SELECT 1 FROM market.price_daily)")).scalar()
        pending = c.execute(text("SELECT count(*) FROM ops.pipeline_runs WHERE status IN ('queued','running')"
                                 )).scalar()
    if not has_prices and not pending:
        s = get_settings()
        if not s.lseg_configured and not s.demo_allowed:
            logger.warning("no market data and no LSEG credentials - production does not seed synthetic prices")
            return
        kind = "full" if s.lseg_configured else "demo_seed"
        logger.info("no market data yet — queuing %s run", kind)
        runner.enqueue(kind, "startup")


def drain_jobs() -> None:
    intel_jobs.drain()


def scheduled_intel(kind: str) -> None:
    if kind == "calendar_refresh" and not get_settings().claude_configured:
        return
    intel_jobs.enqueue(kind, trigger="schedule")


def bootstrap_intel_if_empty() -> None:
    """First start: load CFTC history, and the event calendar when Claude is configured."""
    with get_engine().connect() as c:
        has_cftc = c.execute(text("SELECT EXISTS (SELECT 1 FROM intel.cftc_positions)")).scalar()
        has_cal = c.execute(text("SELECT EXISTS (SELECT 1 FROM intel.calendar_events)")).scalar()
    if not has_cftc:
        intel_jobs.enqueue("cftc_refresh", trigger="startup")
    if not has_cal and get_settings().claude_configured:
        intel_jobs.enqueue("calendar_refresh", trigger="startup")
    with get_engine().connect() as c:
        pulled = c.execute(text("SELECT EXISTS (SELECT 1 FROM intel.sheet_sources WHERE status <> 'never')")).scalar()
    if not pulled:
        intel_jobs.enqueue("sheet_refresh", trigger="startup")


_stop = threading.Event()
WATCHDOG_SECONDS = 10

# Scheduled callables currently executing (all run in the scheduler's threads). Read when the leader lock is
# lost: idle -> step down in-process; busy -> exit, so a job never keeps running without its locks.
_running = 0
_running_lock = threading.Lock()


def _tracked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        global _running
        with _running_lock:
            _running += 1
        try:
            return fn(*args, **kwargs)
        finally:
            with _running_lock:
                _running -= 1
    return wrapper


def jobs_running() -> int:
    with _running_lock:
        return _running


def main() -> None:
    s = get_settings()
    configure_logging(s.log_level)
    signal.signal(signal.SIGTERM, lambda *_: _stop.set())
    serve(_stop, s.worker_standby_poll_seconds, lambda: _start_scheduler(s))
    logger.info("worker stopped")


def serve(stop: threading.Event, poll_seconds: float, start, watchdog_seconds: float = WATCHDOG_SECONDS,
          key: int = leader.WORKER_LEADER_KEY) -> None:
    """Active/standby loop (app/core/leader.py). With one worker the lock is taken at once - today's behaviour.

    Losing the lock (its database session ended: an RDS failover, or pg_terminate_backend - guideline test T6)
    while idle steps this worker back to standby inside the same process, so the container is NOT restarted.
    Losing it while a job is running exits the process instead: that job's own advisory lock went with the same
    sessions, and the job must not carry on beside the new active worker; its run is marked failed by the next
    active worker's recovery and Docker restarts this container as a standby.
    """
    while True:
        lock = leader.acquire(stop, poll_seconds, key)
        if lock is None:
            return  # stopped while standby
        logger.info("this worker is the active scheduler")
        sched = None
        lost = False
        try:
            sched = start()
            while not stop.wait(watchdog_seconds):
                if not leader.alive(lock):
                    lost = True
                    break
        finally:
            if sched is not None:
                sched.shutdown(wait=False)
            leader.release(lock)
        if not lost:
            return  # SIGTERM
        if jobs_running():
            logger.error("lost the leader lock while a job was running - exiting; Docker restarts this worker")
            os._exit(3)
        logger.warning("lost the leader lock while idle - back to standby (no restart)")


def _start_scheduler(s) -> BackgroundScheduler:
    recovered = runner.recover_interrupted()
    if recovered:
        logger.warning("%s interrupted run(s) marked failed", recovered)
    recovered = intel_jobs.recover_interrupted()
    if recovered:
        logger.warning("%s interrupted job(s) marked failed", recovered)
    bootstrap_data_if_empty()
    bootstrap_intel_if_empty()

    sched = BackgroundScheduler(timezone=s.pipeline_tz)
    sched.add_job(_tracked(scheduled_run), CronTrigger.from_crontab(s.pipeline_cron, timezone=s.pipeline_tz),
                  id="daily_pipeline", max_instances=1, coalesce=True, misfire_grace_time=3600)
    sched.add_job(_tracked(drain_queue), "interval", seconds=5, id="queue", max_instances=1, coalesce=True)
    # Intelligence jobs run in their own thread, so a long Claude call never delays the price pipeline.
    sched.add_job(_tracked(drain_jobs), "interval", seconds=5, id="jobs", max_instances=1, coalesce=True)
    intel = _tracked(scheduled_intel)
    sched.add_job(intel, CronTrigger.from_crontab(s.cftc_cron, timezone=s.pipeline_tz),
                  args=["cftc_refresh"], id="cftc", max_instances=1, coalesce=True, misfire_grace_time=6 * 3600)
    sched.add_job(intel, CronTrigger.from_crontab(s.calendar_cron, timezone=s.pipeline_tz),
                  args=["calendar_refresh"], id="calendar", max_instances=1, coalesce=True, misfire_grace_time=3600)
    sched.add_job(intel, CronTrigger.from_crontab(s.sheets_cron, timezone=s.pipeline_tz),
                  args=["sheet_refresh"], id="sheets", max_instances=1, coalesce=True, misfire_grace_time=3600)
    sched.add_job(_tracked(housekeeping), "cron", hour=3, minute=15, id="housekeeping")
    sched.start()
    logger.info("worker started — schedule %r (%s)", s.pipeline_cron, s.pipeline_tz)
    return sched


if __name__ == "__main__":
    main()
