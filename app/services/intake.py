"""Inbound email pipeline: dedupe, ignore rules, threading, classify, create, auto-reply."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import logctx
from app.classifier.base import Classifier, EmailInput
from app.classifier.keyword import KeywordClassifier
from app.classifier.policy import apply_policy
from app.config import get_settings
from app.db import utcnow
from app.mail.base import MailGateway, RawInbound
from app.mail.parser import ParsedEmail, parse_eml
from app.models import Attachment, Department, EmailLog, Ticket, TriageLog, User
from app.services import outbox, routing, tickets

logger = logging.getLogger("app.intake")

TICKET_RE = re.compile(r"\[(TKT-\d{4}-\d{5})\]")
IGNORED_SENDER_RE = re.compile(r"mailer-daemon|postmaster|no-?reply", re.IGNORECASE)
SENDER_RE = re.compile(r"^[^@\s,;<>()\"\\]+@[^@\s,;<>()\"\\]+$")
AUTO_REPLY_LIMIT_PER_HOUR = 3
STAFF_NOTE_MAX_CHARS = 2000


@dataclass
class IntakeResult:
    action: str  # created | threaded | duplicate | ignored
    ticket: Ticket | None = None
    reason: str | None = None


def _ignore_reason(p: ParsedEmail, support_email: str) -> str | None:
    if not SENDER_RE.match(p.from_addr):
        # also guarantees the auto-reply recipient is exactly one plain address
        return "missing or malformed sender address"
    if p.from_addr == support_email.strip().lower():
        return "sent by the support address"
    auto = p.headers.get("auto-submitted")
    if auto is not None and auto.strip().lower() != "no":
        return f"Auto-Submitted: {auto.strip()}"
    prec = p.headers.get("precedence", "").strip().lower()
    if prec in ("bulk", "list", "junk"):
        return f"Precedence: {prec}"
    local = p.from_addr.split("@")[0]
    if IGNORED_SENDER_RE.search(local):
        return "automated sender address"
    return None


def _find_thread_ticket(db: Session, p: ParsedEmail, raw: RawInbound | None = None) -> Ticket | None:
    # rule 1: ticket number in subject
    m = TICKET_RE.search(p.subject)
    if m:
        t = db.scalar(select(Ticket).where(Ticket.number == m.group(1)))
        if t:
            return t
    # rule 2: In-Reply-To / References match an outbound message id
    ids = ([p.in_reply_to] if p.in_reply_to else []) + list(p.references)
    if ids:
        row = db.scalar(
            select(EmailLog)
            .where(
                EmailLog.direction == "outbound",
                EmailLog.message_id.in_(ids),
                EmailLog.ticket_id.is_not(None),
            )
            .order_by(EmailLog.id.desc())
        )
        if row:
            return db.get(Ticket, row.ticket_id)
    # rule 3: Gmail threadId (newest ticket wins if a closed ticket spawned a follow-up in the same thread)
    if raw is not None and raw.thread_id:
        t = db.scalar(
            select(Ticket).where(Ticket.gmail_thread_id == raw.thread_id).order_by(Ticket.id.desc()).limit(1)
        )
        if t:
            return t
    return None


def _save_attachments(db: Session, p: ParsedEmail, log: EmailLog, ticket: Ticket, now) -> None:
    """Persist attachments (limits already applied by the parser); oversized ones are metadata only."""
    if not p.attachments:
        return
    db.flush()  # need log.id
    for a in p.attachments:
        db.add(
            Attachment(
                email_log_id=log.id,
                ticket_id=ticket.id,
                filename=a.filename,
                content_type=a.content_type,
                size_bytes=a.size_bytes,
                stored=a.stored,
                data=a.data if a.stored else None,
                created_at=now,
            )
        )
        if not a.stored:
            tickets.add_history(
                db, ticket, "note", actor_label="system",
                note=f"Attachment too large, not stored: {a.filename} ({a.size_bytes} bytes)", now=now,
            )


def _inbound_log(p: ParsedEmail, raw: RawInbound, kind: str, status: str, ticket: Ticket | None, now) -> EmailLog:
    return EmailLog(
        ticket_id=ticket.id if ticket else None,
        direction="inbound",
        kind=kind,
        message_id=p.message_id,
        in_reply_to=p.in_reply_to,
        references_hdr=" ".join(p.references) or None,
        gmail_id=raw.gmail_id,
        gmail_thread_id=raw.thread_id,
        from_addr=p.from_addr,
        to_addr=p.to_addr,
        subject=(p.subject or "(no subject)")[:300],
        body_text=p.body_text or "(empty)",
        status=status,
        created_at=now,
    )


def process_inbound(
    db: Session,
    raw: RawInbound | bytes,
    classifier: Classifier,
    gateway: MailGateway | None = None,
    *,
    now: datetime | None = None,
) -> IntakeResult:
    """Process one inbound email in a single transaction (commits on success).

    `gateway` is accepted for interface parity; sending happens via outbox.send_pending().
    """
    if isinstance(raw, bytes):
        raw = RawInbound(raw=raw)
    settings = get_settings()
    now = now or utcnow()
    p = parse_eml(raw.raw)

    # dedupe
    conds = [EmailLog.message_id == p.message_id]
    if raw.gmail_id:
        conds.append(EmailLog.gmail_id == raw.gmail_id)
    existing = db.scalar(select(EmailLog).where(EmailLog.direction == "inbound", or_(*conds)))
    if existing:
        return IntakeResult("duplicate", db.get(Ticket, existing.ticket_id) if existing.ticket_id else None)

    bound: list[tuple] = []
    try:
        result = _process_new(db, raw, p, classifier, settings, now, bound)
        db.commit()
        logger.info("inbound processed", extra={"event": "intake", "action": result.action})
        return result
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(EmailLog).where(EmailLog.direction == "inbound", or_(*conds)))
        if existing:
            return IntakeResult("duplicate", db.get(Ticket, existing.ticket_id) if existing.ticket_id else None)
        raise
    except Exception:
        db.rollback()  # never leave a half-written ticket in the caller's session
        raise
    finally:
        for tokens in reversed(bound):
            logctx.reset_ticket(tokens)


def _triage_log(ticket: Ticket, email: EmailInput, c, decision, now) -> TriageLog:
    """One row per classification (SPEC 11.6). No prompt or email text: only hashes and sizes."""
    from app.classifier.llm import input_fingerprint
    from app.classifier.prompt import PROMPT_HASH, PROMPT_VERSION

    t = c.trace or {}
    input_hash, input_chars = input_fingerprint(email)
    return TriageLog(
        ticket_id=ticket.id,
        created_at=now,
        source=t.get("source") or c.source,
        model=(t.get("model") or c.model),
        prompt_version=t.get("prompt_version") or PROMPT_VERSION,
        prompt_hash=t.get("prompt_hash") or PROMPT_HASH,
        input_hash=t.get("input_hash") or input_hash,
        input_chars=t.get("input_chars") or input_chars,
        parsed_ok=bool(t.get("parsed_ok", True)),  # keyword results always "parse"
        stop_reason=(t.get("stop_reason") or None),
        latency_ms=int(t.get("latency_ms") or 0),
        input_tokens=t.get("input_tokens"),
        output_tokens=t.get("output_tokens"),
        request_id=t.get("request_id"),
        error=(t.get("error") or None) and str(t["error"])[:500],
        raw_response=t.get("raw_response"),
        final_department=decision.department_code,
        final_confidence=decision.confidence,
        needs_triage=decision.needs_triage,
    )


def _process_new(db, raw, p: ParsedEmail, classifier, settings, now, bound: list | None = None) -> IntakeResult:
    bound = bound if bound is not None else []

    # ignore rules
    reason = _ignore_reason(p, settings.SUPPORT_EMAIL)
    if reason:
        db.add(_inbound_log(p, raw, "ignored", "ignored", None, now))
        db.flush()
        return IntakeResult("ignored", None, reason)

    # threading
    followup_of: str | None = None
    ticket = _find_thread_ticket(db, p, raw)
    if ticket is not None:
        bound.append(logctx.set_ticket(ticket))
        from_requester = p.from_addr == ticket.requester_email
        staff = None
        if not from_requester:
            staff = db.scalar(select(User).where(User.email == p.from_addr, User.is_active.is_(True)))
        if staff is not None:
            # A lead/admin/agent answering by email (typically a reply to an escalation mail,
            # which carries the [TKT-...] tag): keep it as an internal note, never as a
            # requester reply. From is spoofable, so it has no status or escalation-clock effect.
            log = _inbound_log(p, raw, "escalation", "processed", ticket, now)
            db.add(log)
            _save_attachments(db, p, log, ticket, now)
            tickets.add_history(
                db, ticket, "note", actor_label=f"{staff.name} (by email)"[:60],
                note=f"Internal note: {p.body_text[:STAFF_NOTE_MAX_CHARS]}", now=now,
            )
            ticket.updated_at = now
            db.flush()
            return IntakeResult("threaded", ticket)
        if ticket.status == "closed":
            followup_of = ticket.number
        else:
            log = _inbound_log(p, raw, "requester_reply", "processed", ticket, now)
            db.add(log)
            _save_attachments(db, p, log, ticket, now)
            ticket.updated_at = now
            if not from_requester:
                # Anyone can put a (guessable) ticket number in a subject. The message is kept
                # and shown with its real sender, but only the requester's own address can
                # reopen a ticket or move it out of `waiting`.
                tickets.add_history(
                    db, ticket, "note", actor_label="system",
                    note=f"Reply received from {p.from_addr}, who is not the requester; status unchanged", now=now,
                )
                db.flush()
                return IntakeResult("threaded", ticket)
            ticket.last_requester_activity_at = now
            if ticket.status == "waiting":
                tickets.transition(db, ticket, "in_progress", actor_label="requester", now=now)
            elif ticket.status == "resolved":
                tickets.transition(db, ticket, "open", actor_label="requester", note="Reopened by requester reply", now=now)
            db.flush()
            return IntakeResult("threaded", ticket)

    # new ticket
    body = p.body_text
    if followup_of:
        body = f"Follow-up to {followup_of}\n\n{body}"
    email = EmailInput(
        subject=p.subject,
        body=body,
        sender=p.from_addr,
        attachment_names=tuple(a.filename for a in p.attachments),
    )
    c = classifier.classify(email)
    kw = c if c.source == "keyword" else KeywordClassifier().classify(email)
    decision = apply_policy(c, kw, email, settings.CLASSIFIER_CONFIDENCE_THRESHOLD)

    ticket = tickets.create_ticket(
        db,
        requester_email=p.from_addr,
        requester_name=p.from_name,
        subject=p.subject,
        body=body,
        classification=c,
        decision=decision,
        gmail_thread_id=raw.thread_id,
        now=now,
    )
    bound.append(logctx.set_ticket(ticket))
    log = _inbound_log(p, raw, "new_request", "processed", ticket, now)
    db.add(log)
    _save_attachments(db, p, log, ticket, now)
    db.add(_triage_log(ticket, email, c, decision, now))

    # auto-reply with loop guard
    recent = db.scalars(
        select(EmailLog.id).where(
            EmailLog.direction == "outbound",
            EmailLog.kind == "auto_reply",
            EmailLog.to_addr == ticket.requester_email,
            EmailLog.created_at > now - timedelta(hours=1),
        )
    ).all()
    if len(recent) < AUTO_REPLY_LIMIT_PER_HOUR:
        dept = db.get(Department, ticket.department_id) if ticket.department_id else None
        outbox.queue_email(
            db, ticket, "auto_reply", ticket.requester_email, "auto_reply",
            {
                "requester_name": ticket.requester_name or ticket.requester_email,
                "summary": ticket.summary or ticket.subject,
                "department": dept.name if dept else "our triage team (your request is being reviewed)",
                "first_response_hours": routing.first_response_hours(ticket.priority),
            },
            in_reply_to=p.message_id,
            now=now,
            dedupe_key=f"auto:{ticket.id}",
        )
    return IntakeResult("created", ticket)
