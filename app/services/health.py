"""Failed jobs, admin alerts and retention (SPEC 11.2, 11.3, 11.6).

Everything here is best-effort: recording a failure must never raise into the job that
failed. Functions commit on their own, so call them after `db.rollback()`.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.models import AdminAlert, EmailLog, FailedJob, TriageLog, User

logger = logging.getLogger("app.health")

ALERT_EMAIL_INTERVAL = timedelta(hours=6)
# Alerts whose likely cause is the mail channel are never emailed (SPEC 11.3).
EMAILED_ALERT_KEYS = frozenset({"intake_failed", "escalate_failing"})
ALERT_KEYS = ("gmail_auth", "poll_failing", "outbound_failed", "intake_failed", "escalate_failing")
POISON_AFTER = 3  # consecutive intake failures before a message is parked
POLL_ALERT_AFTER = 3
ESCALATE_ALERT_AFTER = 2
TRIAGE_LOG_RETENTION = timedelta(days=90)
FAILED_JOB_RETENTION = timedelta(days=30)


def _scrub_error(exc: BaseException) -> tuple[str, str]:
    """(type name, message capped at 1,000 chars). SQL parameters are already hidden by the engine."""
    return type(exc).__name__[:100], (str(exc) or type(exc).__name__)[:1000]


# ------------------------------------------------------------------ failed jobs
def record_failure(db: Session, job: str, ref: str | None, exc: BaseException, now: datetime | None = None) -> FailedJob | None:
    """Upsert the failed_jobs row for this fingerprint and commit. Never raises."""
    now = now or utcnow()
    fingerprint = f"intake:{ref}" if job == "intake" else f"job:{job}"
    etype, msg = _scrub_error(exc)
    try:
        row = db.scalar(select(FailedJob).where(FailedJob.fingerprint == fingerprint))
        if row is None:
            row = FailedJob(
                fingerprint=fingerprint, job=job, ref=ref, status="open", attempts=1,
                error_type=etype, error=msg, first_failed_at=now, last_failed_at=now,
            )
            db.add(row)
        elif row.status == "open":
            row.attempts += 1
            row.error_type, row.error, row.last_failed_at = etype, msg, now
        else:  # resolved or dismissed: a new failure reopens it
            row.status, row.attempts = "open", 1
            row.error_type, row.error = etype, msg
            row.first_failed_at = row.last_failed_at = now
            row.resolved_at = row.resolved_by_user_id = None
        db.commit()
        return row
    except Exception:
        logger.exception("could not record failed job %s", fingerprint)
        try:
            db.rollback()
        except Exception:
            pass
        return None


def resolve(db: Session, fingerprint: str, by_user: User | None = None, now: datetime | None = None) -> bool:
    """Mark an open failed job resolved. Returns True if a row changed. Never raises."""
    try:
        row = db.scalar(select(FailedJob).where(FailedJob.fingerprint == fingerprint, FailedJob.status == "open"))
        if row is None:
            return False
        row.status = "resolved"
        row.resolved_at = now or utcnow()
        row.resolved_by_user_id = by_user.id if by_user else None
        db.commit()
        return True
    except Exception:
        logger.exception("could not resolve failed job %s", fingerprint)
        try:
            db.rollback()
        except Exception:
            pass
        return False


def resolve_job(db: Session, job: str) -> bool:
    return resolve(db, f"job:{job}")


def dismiss(db: Session, row: FailedJob, by_user: User, now: datetime | None = None) -> None:
    row.status = "dismissed"
    row.resolved_at = now or utcnow()
    row.resolved_by_user_id = by_user.id


def open_intake_count(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(FailedJob).where(FailedJob.job == "intake", FailedJob.status == "open")) or 0


# ------------------------------------------------------------------ alerts
def raise_alert(db: Session, key: str, message: str, now: datetime | None = None) -> AdminAlert | None:
    """Upsert one alert row per key and commit; email admins for non-channel keys at most every 6 h.

    Never raises (an alert failure must not break the job that raised it).
    """
    now = now or utcnow()
    try:
        row = db.scalar(select(AdminAlert).where(AdminAlert.key == key))
        if row is None:
            row = AdminAlert(key=key, status="open", message=message[:300], count=1,
                             first_seen_at=now, last_seen_at=now)
            db.add(row)
        elif row.status == "open":
            row.count += 1
            row.last_seen_at = now
            row.message = message[:300]
        else:
            row.status, row.count = "open", 1
            row.message = message[:300]
            row.first_seen_at = row.last_seen_at = now
            row.resolved_at = row.resolved_by_user_id = None
        db.commit()  # the alert itself is recorded even if queueing its email fails below
    except Exception:
        logger.exception("could not raise alert %s", key)
        try:
            db.rollback()
        except Exception:
            pass
        return None
    try:
        if key in EMAILED_ALERT_KEYS and (
            row.last_emailed_at is None or now - row.last_emailed_at >= ALERT_EMAIL_INTERVAL
        ):
            if _email_admins(db, row, now):
                row.last_emailed_at = now
            db.commit()
        return row
    except Exception:
        logger.exception("could not raise alert %s", key)
        try:
            db.rollback()
        except Exception:
            pass
        return None


def _email_admins(db: Session, alert: AdminAlert, now: datetime) -> int:
    from app.services import outbox  # outbox imports this module lazily too

    bucket = int(now.timestamp() // ALERT_EMAIL_INTERVAL.total_seconds())
    link = get_settings().BASE_URL.rstrip("/") + "/admin/health"
    admins = db.scalars(select(User).where(User.role == "admin", User.is_active.is_(True)).order_by(User.id)).all()
    queued = 0
    for admin in admins:
        row = outbox.queue_email(
            db, None, "alert", admin.email, "alert",
            {"recipient_name": admin.name, "alert_message": alert.message, "count": alert.count, "link": link},
            subject=f"[Helpdesk alert] {alert.message}"[:300],
            dedupe_key=f"alert:{alert.key}:{bucket}:u{admin.id}", now=now,
        )
        queued += 1 if row is not None else 0
    return queued


def resolve_alert(
    db: Session, key: str, by_user: User | None = None, now: datetime | None = None,
    *, unless_seen_since: datetime | None = None,
) -> bool:
    """Resolve an open alert and commit. Never raises.

    `unless_seen_since`: leave it open if it was raised again at or after that time (a job run
    that succeeded at one step but tripped the same alert at another must not flap it).
    """
    try:
        row = db.scalar(select(AdminAlert).where(AdminAlert.key == key, AdminAlert.status == "open"))
        if row is None:
            return False
        if unless_seen_since is not None and row.last_seen_at >= unless_seen_since:
            return False
        row.status = "resolved"
        row.resolved_at = now or utcnow()
        row.resolved_by_user_id = by_user.id if by_user else None
        db.commit()
        return True
    except Exception:
        logger.exception("could not resolve alert %s", key)
        try:
            db.rollback()
        except Exception:
            pass
        return False


def sync_intake_alert(db: Session) -> None:
    """Auto-resolve `intake_failed` once no open intake failures remain."""
    try:
        if open_intake_count(db) == 0:
            resolve_alert(db, "intake_failed")
    except Exception:
        logger.exception("could not sync intake alert")


def open_alerts(db: Session) -> list[AdminAlert]:
    return list(db.scalars(select(AdminAlert).where(AdminAlert.status == "open").order_by(AdminAlert.id)))


# ------------------------------------------------------------------ dashboard helpers
def outbox_counts(db: Session) -> dict[str, int]:
    rows = db.execute(
        select(EmailLog.status, func.count()).where(EmailLog.direction == "outbound").group_by(EmailLog.status)
    ).all()
    return {status: n for status, n in rows}


# ------------------------------------------------------------------ retention
def purge_old(db: Session, now: datetime | None = None) -> dict[str, int]:
    """Delete triage_logs older than 90 days and closed failed_jobs older than 30 days. Never raises."""
    now = now or utcnow()
    try:
        logs = db.execute(delete(TriageLog).where(TriageLog.created_at < now - TRIAGE_LOG_RETENTION)).rowcount
        jobs = db.execute(
            delete(FailedJob).where(
                FailedJob.status.in_(("resolved", "dismissed")),
                FailedJob.resolved_at < now - FAILED_JOB_RETENTION,
            )
        ).rowcount
        db.commit()
        return {"triage_logs": logs or 0, "failed_jobs": jobs or 0}
    except Exception:
        logger.exception("retention purge failed")
        try:
            db.rollback()
        except Exception:
            pass
        return {"triage_logs": 0, "failed_jobs": 0}
