"""Outbound email queue: queue_email() inserts, send_pending() delivers."""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.mail.base import MailGateway, OutboundEmail
from app.mail.parser import normalize_message_id
from app.mail.templates import render_body, render_subject
from app.models import Department, EmailLog, Ticket, User

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 3


def queue_email(
    db: Session,
    ticket: Ticket,
    kind: str,
    to: str,
    template: str,
    ctx: dict,
    *,
    subject: str | None = None,
    reply: bool = False,
    in_reply_to: str | None = None,
    thread_id: str | None = None,
    now: datetime | None = None,
) -> EmailLog:
    """Insert a queued outbound email_log row in the caller's transaction."""
    settings = get_settings()
    row = EmailLog(
        ticket_id=ticket.id,
        direction="outbound",
        kind=kind,
        in_reply_to=in_reply_to,
        references_hdr=in_reply_to,
        gmail_thread_id=thread_id or ticket.gmail_thread_id,
        from_addr=settings.SUPPORT_EMAIL,
        to_addr=to,
        subject=render_subject(ticket.number, subject or ticket.subject, reply=reply)[:300],
        body_text=render_body(template, {"number": ticket.number, **ctx}),
        status="queued",
        attempts=0,
        created_at=now or utcnow(),
    )
    db.add(row)
    db.flush()
    return row


def queue_escalation_email(
    db: Session, ticket: Ticket, recipient: User, reason: str, now: datetime | None = None
) -> EmailLog:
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
        now=now,
    )


def send_pending(db: Session, gateway: MailGateway) -> int:
    """Send queued rows oldest first. Failures never raise. Returns number delivered."""
    rows = db.scalars(
        select(EmailLog)
        .where(EmailLog.direction == "outbound", EmailLog.status == "queued")
        .order_by(EmailLog.created_at, EmailLog.id)
    ).all()
    delivered = 0
    for row in rows:
        msg = OutboundEmail(
            to=row.to_addr,
            from_addr=row.from_addr,
            subject=row.subject,
            body=row.body_text,
            in_reply_to=row.in_reply_to,
            references=[row.references_hdr] if row.references_hdr else [],
            thread_id=row.gmail_thread_id,
            auto_submitted=row.kind in ("auto_reply", "status_update", "escalation"),
        )
        try:
            result = gateway.send(msg)
            row.message_id = normalize_message_id(result.message_id)
            row.gmail_id = result.gmail_id
            if result.thread_id:
                row.gmail_thread_id = result.thread_id
            row.status = "logged" if getattr(gateway, "logs_only", False) else "sent"
            row.sent_at = utcnow()
            row.attempts += 1
            row.error = None
            delivered += 1
        except Exception as exc:  # a mail failure must never break ticket flow
            logger.warning("send failed for email_log %s: %s", row.id, exc)
            row.attempts += 1
            row.error = str(exc)[:1000]
            if row.attempts >= MAX_ATTEMPTS:
                row.status = "failed"
        db.commit()
    return delivered
