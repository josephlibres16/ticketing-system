"""Outbound email queue: queue_email() inserts, send_pending() delivers (SPEC 11.1, 11.4).

Exactly-once: every row has a unique `dedupe_key` (queue side) and is claimed as `sending`
with our own Message-ID before the gateway call, so a crash between "Gmail accepted it" and
"we committed" is recovered by looking the mail up by Message-ID (send side).
"""
from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import logctx
from app.config import get_settings
from app.db import utcnow
from app.mail.base import MailGateway, OutboundEmail
from app.mail.gmail import is_channel_error
from app.mail.parser import normalize_message_id
from app.mail.templates import render_body, render_subject
from app.models import Department, EmailLog, Ticket, User

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
BACKOFF = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2))
CHANNEL_RETRY_DELAY = timedelta(minutes=5)
STALE_SENDING = timedelta(minutes=10)
RUN_BREAKER = 2  # consecutive failures that stop one send_pending run
_send_lock = threading.Lock()


def key_exists(db: Session, dedupe_key: str) -> bool:
    return db.scalar(select(EmailLog.id).where(EmailLog.dedupe_key == dedupe_key)) is not None


def queue_email(
    db: Session,
    ticket: Ticket | None,
    kind: str,
    to: str,
    template: str,
    ctx: dict,
    *,
    dedupe_key: str,
    subject: str | None = None,
    reply: bool = False,
    in_reply_to: str | None = None,
    thread_id: str | None = None,
    now: datetime | None = None,
) -> EmailLog | None:
    """Insert a queued outbound email_log row in the caller's transaction.

    Returns None (and inserts nothing) when `dedupe_key` already exists: the caller's own
    change proceeds untouched. The unique constraint is only the backstop for a true race.
    """
    if key_exists(db, dedupe_key):
        logger.info("notification deduplicated", extra={"event": "notification_deduped"})
        return None
    settings = get_settings()
    if ticket is not None:
        subj = render_subject(ticket.number, subject or ticket.subject, reply=reply)[:300]
        body = render_body(template, {"number": ticket.number, **ctx})
    else:
        subj = (subject or "Helpdesk notification")[:300]
        body = render_body(template, ctx)
    row = EmailLog(
        ticket_id=ticket.id if ticket is not None else None,
        direction="outbound",
        kind=kind,
        in_reply_to=in_reply_to,
        references_hdr=in_reply_to,
        gmail_thread_id=(thread_id or ticket.gmail_thread_id) if ticket is not None else thread_id,
        from_addr=settings.SUPPORT_EMAIL,
        to_addr=to,
        subject=subj,
        body_text=body,
        status="queued",
        attempts=0,
        dedupe_key=dedupe_key[:120],
        created_at=now or utcnow(),
    )
    db.add(row)
    db.flush()
    return row


def queue_escalation_email(
    db: Session, ticket: Ticket, recipient: User, reason: str, now: datetime | None = None,
    *, dedupe_key: str,
) -> EmailLog | None:
    """Queue an `escalation`-kind email to a lead/admin (urgent heads-up, E1, E2, E4)."""
    dept = db.get(Department, ticket.department_id) if ticket.department_id else None
    return queue_email(
        db, ticket, "escalation", recipient.email, "escalation",
        {
            "recipient_name": recipient.name,
            "ticket_subject": ticket.subject,
            "priority": ticket.priority,
            "department": dept.name if dept else "Needs triage",
            "reason": reason,
            "link": get_settings().BASE_URL.rstrip("/") + f"/tickets/{ticket.number}",
        },
        dedupe_key=dedupe_key, now=now,
    )


def _make_message_id(row: EmailLog, number: str | None) -> str:
    domain = get_settings().SUPPORT_EMAIL.rsplit("@", 1)[-1] or "localhost"
    stem = (number or "mail").lower()
    return f"{stem}.{row.id}.{uuid.uuid4().hex[:8]}@{domain}"


def _alert(db: Session, key: str, message: str, now: datetime) -> None:
    from app.services import health  # health imports this module lazily

    health.raise_alert(db, key, message, now)


def send_pending(db: Session, gateway: MailGateway, now: datetime | None = None) -> int:
    """Send queued rows oldest first. Failures never raise. Returns number delivered.

    Serialised by a process-wide lock: a router flushing right after its commit and the
    scheduler's tick would otherwise both read the same `queued` row and send it twice.
    """
    with _send_lock:
        return _send_pending(db, gateway, now or utcnow())


def _recover_stale(db: Session, gateway: MailGateway, now: datetime) -> bool:
    """Resolve rows left `sending` by a crash. Returns False if the run should stop (channel down)."""
    stale = db.scalars(
        select(EmailLog)
        .where(
            EmailLog.direction == "outbound", EmailLog.status == "sending",
            EmailLog.last_attempt_at < now - STALE_SENDING,
        )
        .order_by(EmailLog.id)
        .execution_options(populate_existing=True)
    ).all()
    for row in stale:
        with logctx.bind(ticket_id=row.ticket_id):
            try:
                found = gateway.find_sent(row.message_id) if row.message_id else None
            except Exception as exc:
                logger.warning("find_sent failed for email_log %s: %s", row.id, type(exc).__name__)
                if is_channel_error(exc):
                    _alert(db, "gmail_auth", "Gmail authentication or configuration problem", now)
                    return False
                continue
            if found is not None:
                row.status = "logged" if getattr(gateway, "logs_only", False) else "sent"
                row.gmail_id = found.gmail_id or row.gmail_id
                if found.thread_id:
                    row.gmail_thread_id = found.thread_id
                row.sent_at = now
                row.error = None
                logger.info("recovered interrupted send", extra={"event": "send_recovered", "email_log_id": row.id})
            else:
                row.status = "queued"
                row.next_attempt_at = None
                logger.info("requeued interrupted send", extra={"event": "send_requeued", "email_log_id": row.id})
    if stale:
        try:
            db.commit()
        except Exception:
            logger.exception("could not record outbox recovery")
            db.rollback()
            return False
    return True


def _send_pending(db: Session, gateway: MailGateway, now: datetime) -> int:
    try:
        if not _recover_stale(db, gateway, now):
            return 0
        rows = db.scalars(
            select(EmailLog)
            .where(
                EmailLog.direction == "outbound", EmailLog.status == "queued",
                (EmailLog.next_attempt_at.is_(None)) | (EmailLog.next_attempt_at <= now),
            )
            .order_by(EmailLog.created_at, EmailLog.id)
            .execution_options(populate_existing=True)  # see rows another session just sent
        ).all()
    except Exception:
        logger.exception("could not read the outbox")
        db.rollback()
        return 0
    delivered = 0
    consecutive_failures = 0
    for row in rows:
        ticket_number = db.scalar(select(Ticket.number).where(Ticket.id == row.ticket_id)) if row.ticket_id else None
        with logctx.bind(ticket_id=row.ticket_id, ticket=ticket_number):
            # an earlier attempt with this Message-ID may have reached Gmail although it raised
            # (timeout / connection reset after the request went out): look before resending
            retry_lookup = row.last_attempt_at is not None and bool(row.message_id)
            # 1. claim: persisted before the gateway call so a crash leaves a recoverable `sending` row
            try:
                row.status = "sending"
                row.attempts += 1
                row.last_attempt_at = now
                if not row.message_id:
                    row.message_id = normalize_message_id(_make_message_id(row, ticket_number))
                db.commit()
            except Exception:
                logger.exception("could not claim email_log %s", row.id)
                db.rollback()
                break
            msg = OutboundEmail(
                to=row.to_addr,
                from_addr=row.from_addr,
                subject=row.subject,
                body=row.body_text,
                in_reply_to=row.in_reply_to,
                references=[row.references_hdr] if row.references_hdr else [],
                thread_id=row.gmail_thread_id,
                auto_submitted=row.kind in ("auto_reply", "status_update", "escalation", "sla_reminder", "alert"),
                message_id=row.message_id,
            )
            stop = False
            try:
                # 2. send (unless a previous, apparently failed, attempt was delivered after all)
                result = gateway.find_sent(row.message_id) if retry_lookup else None
                if result is not None:
                    logger.info("earlier attempt was delivered", extra={"event": "send_recovered", "email_log_id": row.id})
                else:
                    result = gateway.send(msg)
                if result.message_id:  # keep the read-back: Gmail may have rewritten the header
                    row.message_id = normalize_message_id(result.message_id)
                row.gmail_id = result.gmail_id
                if result.thread_id:
                    row.gmail_thread_id = result.thread_id
                row.status = "logged" if getattr(gateway, "logs_only", False) else "sent"
                row.sent_at = now
                row.error = None
                row.next_attempt_at = None
                delivered += 1
                consecutive_failures = 0
            except Exception as exc:  # a mail failure must never break ticket flow
                row.error = f"{type(exc).__name__}: {exc}"[:1000]
                if is_channel_error(exc):
                    # the channel (not this mail) is broken: give the attempt back and stop the run
                    row.attempts -= 1
                    row.status = "queued"
                    row.next_attempt_at = now + CHANNEL_RETRY_DELAY
                    stop = True
                    logger.warning("mail channel error", extra={"event": "channel_error", "email_log_id": row.id})
                    _alert(db, "gmail_auth", "Gmail authentication or configuration problem: mail is paused", now)
                else:
                    consecutive_failures += 1
                    logger.warning(
                        "send failed",
                        extra={"event": "send_failed", "email_log_id": row.id, "attempts": row.attempts},
                    )
                    if row.attempts >= MAX_ATTEMPTS:
                        row.status = "failed"
                        row.next_attempt_at = None
                        _alert(db, "outbound_failed", "An outbound email failed permanently", now)
                    else:
                        row.status = "queued"
                        row.next_attempt_at = now + BACKOFF[min(row.attempts, len(BACKOFF)) - 1]
                    if consecutive_failures >= RUN_BREAKER:
                        stop = True
            try:
                db.commit()
            except Exception:  # e.g. dropped DB connection: the row stays `sending` and is recovered later
                logger.exception("could not record outbox result for email_log %s", row.id)
                db.rollback()
                break
            if stop:
                break
    return delivered
