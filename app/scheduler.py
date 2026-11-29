"""Background jobs: `run_tick(job)` plus the APScheduler wiring (SPEC section 6, 11.2, 11.3).

Each job has its own module-level lock so the in-process scheduler and POST /internal/tick
cannot overlap; a run that finds its lock held is skipped, not queued.

Failures are recorded in `failed_jobs` (after a rollback, on a fresh session where needed)
and surface as admin alerts; a later success resolves them.
"""
from __future__ import annotations

import logging
import threading
from collections import Counter
from datetime import datetime

from app import logctx
from app.classifier.factory import get_classifier
from app.config import Settings, get_settings
from app.db import SessionLocal, utcnow
from app.mail.factory import get_gateway
from app.mail.gmail import is_channel_error
from app.services import health, intake, outbox
from app.services.escalation import run_escalations

logger = logging.getLogger("app.scheduler")

JOBS = ("poll", "escalate")
_locks: dict[str, threading.Lock] = {job: threading.Lock() for job in JOBS}
_last_success: dict[str, datetime] = {}  # in process memory only: "unknown since restart" after a deploy


def last_success() -> dict[str, datetime | None]:
    return {job: _last_success.get(job) for job in JOBS}


def _intake_failed(db, gateway, gmail_id: str, exc: BaseException) -> None:
    """Record an intake failure; park the message in Gmail after POISON_AFTER consecutive failures."""
    row = health.record_failure(db, "intake", gmail_id, exc)
    if row is None or row.attempts < health.POISON_AFTER:
        return
    try:
        gateway.mark_failed(gmail_id)
    except Exception as mexc:
        logger.warning("could not park gmail message %s: %s", gmail_id, type(mexc).__name__)
        if is_channel_error(mexc):
            health.raise_alert(db, "gmail_auth", "Gmail authentication or configuration problem")
        return
    logger.warning("intake message parked", extra={"event": "intake_parked", "gmail_id": gmail_id})
    health.raise_alert(
        db, "intake_failed",
        f"{health.open_intake_count(db)} inbound message(s) failed 3 times and were parked (not retried automatically)",
    )


def _poll(db, gateway, classifier) -> dict:
    started = utcnow()
    counts: Counter = Counter()
    for raw in gateway.fetch_new():
        try:
            res = intake.process_inbound(db, raw, classifier, gateway)
        except Exception as exc:
            # Not marked processed, so the next poll retries it (until it is parked).
            db.rollback()
            counts["error"] += 1
            logger.exception("intake failed", extra={"event": "intake_failed", "gmail_id": raw.gmail_id})
            if raw.gmail_id:
                _intake_failed(db, gateway, raw.gmail_id, exc)
            continue
        counts[res.action] += 1
        if raw.gmail_id:
            try:
                gateway.mark_processed(raw.gmail_id)
            except Exception:
                # Harmless: the next poll re-fetches it and the dedupe check makes it a no-op.
                logger.warning("could not mark %s processed", raw.gmail_id, exc_info=True)
            if health.resolve(db, f"intake:{raw.gmail_id}"):
                health.sync_intake_alert(db)
    counts["sent"] = outbox.send_pending(db, gateway)
    # a full poll cycle worked: clear the poll-level failure state
    health.resolve_job(db, "poll")
    health.resolve_alert(db, "poll_failing")
    health.resolve_alert(db, "gmail_auth", unless_seen_since=started)
    return dict(counts)


def _escalate(db, gateway) -> dict:
    now = utcnow()
    counts = run_escalations(db, now)
    health.purge_old(db, now)
    counts["sent"] = outbox.send_pending(db, gateway)
    health.resolve_job(db, "escalate")
    health.resolve_alert(db, "escalate_failing")
    return counts


def _record_job_failure(job: str, exc: BaseException, session_factory=None) -> None:
    """Record a whole-run failure on a fresh session (the run's own session may be unusable)."""
    try:
        with (session_factory or SessionLocal)() as db:
            row = health.record_failure(db, job, None, exc)
            if is_channel_error(exc):
                health.raise_alert(db, "gmail_auth", "Gmail authentication or configuration problem")
            if row is None:
                return
            if job == "poll" and row.attempts >= health.POLL_ALERT_AFTER:
                health.raise_alert(db, "poll_failing", f"The mail poll has failed {row.attempts} times in a row")
            elif job == "escalate" and row.attempts >= health.ESCALATE_ALERT_AFTER:
                health.raise_alert(
                    db, "escalate_failing", f"The escalation job has failed {row.attempts} times in a row"
                )
    except Exception:
        logger.exception("could not record %s job failure", job)


def run_tick(job: str, *, session_factory=None, gateway=None, classifier=None) -> dict:
    """Run one job in its own DB session. Never raises; returns a result dict.

    poll: gateway.fetch_new() -> process_inbound -> mark_processed -> send_pending.
    escalate: run_escalations() -> send_pending.
    """
    if job not in _locks:
        raise ValueError(f"unknown job {job!r}; expected one of {JOBS}")
    lock = _locks[job]
    if not lock.acquire(blocking=False):
        logger.info("%s already running; skipping", job)
        return {"skipped": True}
    try:
        with logctx.bind(job=job):
            try:
                settings = get_settings()
                gateway = gateway or get_gateway(settings)
                with (session_factory or SessionLocal)() as db:
                    if job == "poll":
                        result = _poll(db, gateway, classifier or get_classifier(settings))
                    else:
                        result = _escalate(db, gateway)
                _last_success[job] = utcnow()
                return result
            except Exception as exc:
                logger.exception("job failed", extra={"event": "job_failed"})
                _record_job_failure(job, exc, session_factory)
                return {"error": f"{type(exc).__name__}: {exc}"[:300]}
    finally:
        lock.release()


def build_scheduler(settings: Settings | None = None):
    """BackgroundScheduler with both jobs registered (not started)."""
    from apscheduler.schedulers.background import BackgroundScheduler

    settings = settings or get_settings()
    scheduler = BackgroundScheduler(
        job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 30}
    )
    scheduler.add_job(
        run_tick, "interval", args=["poll"], seconds=settings.POLL_INTERVAL_SECONDS,
        id="poll", coalesce=True, max_instances=1,
    )
    scheduler.add_job(
        run_tick, "interval", args=["escalate"], seconds=settings.ESCALATION_INTERVAL_SECONDS,
        id="escalate", coalesce=True, max_instances=1,
    )
    return scheduler
