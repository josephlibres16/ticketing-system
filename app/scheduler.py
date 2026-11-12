"""Background jobs: `run_tick(job)` plus the APScheduler wiring (SPEC section 6).

Each job has its own module-level lock so the in-process scheduler and POST /internal/tick
cannot overlap; a run that finds its lock held is skipped, not queued.
"""
from __future__ import annotations

import logging
import threading
from collections import Counter

from app.classifier.factory import get_classifier
from app.config import Settings, get_settings
from app.db import SessionLocal, utcnow
from app.mail.factory import get_gateway
from app.services import intake, outbox
from app.services.escalation import run_escalations

logger = logging.getLogger("app.scheduler")

JOBS = ("poll", "escalate")
_locks: dict[str, threading.Lock] = {job: threading.Lock() for job in JOBS}


def _poll(db, gateway, classifier) -> dict:
    counts: Counter = Counter()
    for raw in gateway.fetch_new():
        try:
            res = intake.process_inbound(db, raw, classifier, gateway)
        except Exception:
            # Not marked processed, so the next poll retries it.
            db.rollback()
            counts["error"] += 1
            logger.exception("intake failed for gmail message %s", raw.gmail_id)
            continue
        counts[res.action] += 1
        if raw.gmail_id:
            try:
                gateway.mark_processed(raw.gmail_id)
            except Exception:
                # Harmless: the next poll re-fetches it and the dedupe check makes it a no-op.
                logger.warning("could not mark %s processed", raw.gmail_id, exc_info=True)
    counts["sent"] = outbox.send_pending(db, gateway)
    return dict(counts)


def _escalate(db, gateway) -> dict:
    counts = run_escalations(db, utcnow())
    counts["sent"] = outbox.send_pending(db, gateway)
    return counts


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
        settings = get_settings()
        gateway = gateway or get_gateway(settings)
        with (session_factory or SessionLocal)() as db:
            if job == "poll":
                return _poll(db, gateway, classifier or get_classifier(settings))
            return _escalate(db, gateway)
    except Exception as exc:
        logger.exception("%s job failed", job)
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
