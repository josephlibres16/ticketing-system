"""All ticket mutations go through this module."""
from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.classifier.base import Classification
from app.classifier.policy import Decision
from app.config import get_settings
from app.db import utcnow
from app.models import Department, EmailLog, Ticket, TicketCounter, TicketStatusHistory, User
from app.services import outbox, routing

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "triage": {"open"},
    "open": {"in_progress", "waiting", "resolved"},
    "in_progress": {"waiting", "resolved", "open"},
    "waiting": {"in_progress", "resolved"},
    "resolved": {"open", "closed"},
    "closed": set(),
}


STATUS_LABELS = {
    "triage": "Needs triage", "open": "Open", "in_progress": "In progress",
    "waiting": "Waiting for your reply", "resolved": "Resolved", "closed": "Closed",
}
# transitions that email the requester (SPEC 6); reopening from resolved also does
NOTIFY_STATUSES = {"in_progress", "waiting", "resolved"}


class InvalidChange(Exception):
    """A requested ticket change is not allowed (shown to the user as a 400)."""


class InvalidTransition(InvalidChange):
    pass


def latest_inbound_message_id(db: Session, ticket: Ticket) -> str | None:
    db.flush()
    return db.scalar(
        select(EmailLog.message_id)
        .where(
            EmailLog.ticket_id == ticket.id,
            EmailLog.direction == "inbound",
            EmailLog.kind.in_(("new_request", "requester_reply")),  # not staff replies to escalation mail
            EmailLog.from_addr == ticket.requester_email,
            EmailLog.message_id.is_not(None),
        )
        .order_by(EmailLog.id.desc())
        .limit(1)
    )


def queue_status_update(
    db: Session, ticket: Ticket, update: str, now: datetime | None = None, *, history_id: int
) -> EmailLog | None:
    """`history_id` is the ticket_status_history row written for this event (it keys the dedupe)."""
    return outbox.queue_email(
        db, ticket, "status_update", ticket.requester_email, "status_update",
        {
            "requester_name": ticket.requester_name or ticket.requester_email,
            "update": update,
            "status_label": STATUS_LABELS.get(ticket.status, ticket.status),
            "resolved_note": (
                "\nReply within 7 days to reopen; after that, a reply opens a new request.\n"
                if ticket.status == "resolved" else ""
            ),
        },
        reply=True, in_reply_to=latest_inbound_message_id(db, ticket), now=now,
        dedupe_key=f"status:{ticket.id}:{history_id}",
    )


def next_ticket_number(db: Session, now: datetime | None = None) -> str:
    """TKT-YYYY-NNNNN, per-year sequence (year in DISPLAY_TZ). Locks the counter row (PG)."""
    now = now or utcnow()
    year = now.astimezone(ZoneInfo(get_settings().DISPLAY_TZ)).year
    counter = db.get(TicketCounter, year, with_for_update=True)
    if counter is None:
        counter = TicketCounter(year=year, last_value=0)
        db.add(counter)
        db.flush()
    counter.last_value += 1
    db.flush()
    return f"TKT-{year}-{counter.last_value:05d}"


def add_history(
    db: Session,
    ticket: Ticket,
    event_type: str,
    *,
    from_status: str | None = None,
    to_status: str | None = None,
    actor: User | None = None,
    actor_label: str | None = None,
    note: str | None = None,
    now: datetime | None = None,
) -> TicketStatusHistory:
    row = TicketStatusHistory(
        ticket_id=ticket.id,
        event_type=event_type,
        from_status=from_status,
        to_status=to_status,
        actor_user_id=actor.id if actor else None,
        actor_label=actor_label or (actor.name if actor else "system"),
        note=note,
        created_at=now or utcnow(),
    )
    db.add(row)
    return row


def create_ticket(
    db: Session,
    *,
    requester_email: str,
    requester_name: str | None,
    subject: str,
    body: str,
    classification: Classification,
    decision: Decision,
    gmail_thread_id: str | None = None,
    now: datetime | None = None,
) -> Ticket:
    """Create a ticket from a classifier decision, then route it (assignee + SLA)."""
    now = now or utcnow()
    dept: Department | None = None
    triage_reason = decision.triage_reason
    if decision.department_code:
        dept = db.query(Department).filter(Department.code == decision.department_code).one_or_none()
        if dept is None:
            triage_reason = f"Needs triage: unknown department {decision.department_code}"

    reasoning = classification.reasoning or ""
    if triage_reason:
        reasoning = f"{reasoning} | {triage_reason}" if reasoning else triage_reason

    ticket = Ticket(
        number=next_ticket_number(db, now),
        subject=(subject or "(no subject)")[:300],
        body_text=body or "(empty)",
        requester_email=requester_email.lower(),
        requester_name=requester_name[:120] if requester_name else None,
        department_id=dept.id if dept else None,
        status="open" if dept else "triage",
        priority=decision.priority,
        summary=(classification.summary or None) and classification.summary[:200],
        classifier_source=classification.source,
        classifier_model=classification.model,
        classifier_confidence=decision.confidence,
        classifier_reasoning=reasoning or None,
        classifier_raw=json.dumps({k: v for k, v in asdict(classification).items() if k != "trace"}, default=str),
        predicted_department_code=classification.department,
        predicted_priority=classification.priority,
        classification_overridden=False,
        gmail_thread_id=gmail_thread_id,
        last_requester_activity_at=now,
        escalation_level=0,
        sla_breached=False,
        created_at=now,
        updated_at=now,
    )
    db.add(ticket)
    db.flush()

    add_history(
        db, ticket, "created",
        to_status=ticket.status, actor_label="requester",
        note=f"Created from email; routed to {dept.code if dept else 'TRIAGE'}",
        now=now,
    )
    route_ticket(db, ticket, now=now)
    # routing rule 3: urgent tickets also send an immediate heads-up to the department lead
    if ticket.priority == "urgent" and dept is not None and dept.lead_user_id:
        lead = db.get(User, dept.lead_user_id)
        if lead is not None and lead.is_active:
            outbox.queue_escalation_email(
                db, ticket, lead, "Urgent ticket created", now,
                dedupe_key=f"headsup:{ticket.id}:d{dept.id}:u{lead.id}",
            )
    elif ticket.priority == "urgent" and dept is None and classification.is_request:
        # An urgent ticket in triage has no department lead to warn, and its 1 h SLA runs
        # while it waits: tell the admins now (spam / non-requests are excluded).
        admins = db.scalars(select(User).where(User.role == "admin", User.is_active.is_(True)).order_by(User.id))
        for admin in admins:
            outbox.queue_escalation_email(
                db, ticket, admin, "Urgent ticket waiting in the triage queue", now,
                dedupe_key=f"headsup:{ticket.id}:d0:u{admin.id}",
            )
    return ticket


def route_ticket(db: Session, ticket: Ticket, now: datetime | None = None) -> None:
    """Compute SLA deadlines and, if the ticket has a department, pick an assignee."""
    routing.compute_sla(ticket)
    if ticket.department_id is None:
        ticket.assignee_id = None
        return
    assignee = routing.pick_assignee(db, ticket.department_id)
    if assignee:
        ticket.assignee_id = assignee.id
        add_history(
            db, ticket, "assignment", actor_label="system",
            note=f"Assigned to {assignee.name}", now=now,
        )


def transition(
    db: Session,
    ticket: Ticket,
    to_status: str,
    actor: User | None = None,
    *,
    actor_label: str | None = None,
    note: str | None = None,
    now: datetime | None = None,
    notify: bool | None = None,
) -> Ticket:
    """Move a ticket along ALLOWED_TRANSITIONS, writing a history row.

    Queues a `status_update` email (SPEC 6) for in_progress / waiting / resolved and for a
    reopen. `notify=None` means "yes unless the requester caused the change themselves".
    """
    now = now or utcnow()
    from_status = ticket.status
    if to_status not in ALLOWED_TRANSITIONS.get(from_status, set()):
        raise InvalidTransition(f"{from_status} -> {to_status} is not allowed")
    ticket.status = to_status
    ticket.updated_at = now
    if to_status == "resolved":
        ticket.resolved_at = now
    elif to_status == "closed":
        ticket.closed_at = now
    elif to_status == "open" and from_status == "resolved":
        ticket.resolved_at = None  # reopened
    if actor is not None:
        ticket.last_agent_activity_at = now
    hist = add_history(
        db, ticket, "status_change",
        from_status=from_status, to_status=to_status,
        actor=actor, actor_label=actor_label, note=note, now=now,
    )
    db.flush()  # the history id keys the status_update dedupe key
    if notify is None:
        notify = actor_label != "requester"
    reopened = from_status == "resolved" and to_status == "open"
    if notify and (to_status in NOTIFY_STATUSES or reopened):
        text = "Your ticket has been reopened." if reopened else f"The status of your ticket is now: {STATUS_LABELS[to_status]}."
        queue_status_update(db, ticket, text, now, history_id=hist.id)
    db.flush()
    return ticket


# ------------------------------------------------------------------ agent actions
def _touch_agent(ticket: Ticket, now: datetime) -> None:
    ticket.last_agent_activity_at = now
    ticket.updated_at = now


def assign(db: Session, ticket: Ticket, assignee: User, actor: User, now: datetime | None = None) -> Ticket:
    now = now or utcnow()
    if ticket.status == "closed":
        raise InvalidChange("Ticket is closed")
    if ticket.department_id is None:
        raise InvalidChange("Set a department before assigning")
    if (
        assignee.department_id != ticket.department_id
        or not assignee.is_active
        or assignee.role not in ("agent", "lead")
    ):
        raise InvalidChange("Assignee must be an active member of the ticket's department")
    if ticket.assignee_id == assignee.id:
        raise InvalidChange("Already assigned to that user")
    ticket.assignee_id = assignee.id
    _touch_agent(ticket, now)
    add_history(db, ticket, "assignment", actor=actor, note=f"Assigned to {assignee.name}", now=now)
    db.flush()
    return ticket


def set_priority(db: Session, ticket: Ticket, priority: str, actor: User, now: datetime | None = None) -> Ticket:
    now = now or utcnow()
    if priority not in routing.SLA_TABLE:
        raise InvalidChange("Unknown priority")
    if ticket.status == "closed":
        raise InvalidChange("Ticket is closed")
    if priority == ticket.priority:
        raise InvalidChange("Priority is unchanged")
    old = ticket.priority
    ticket.priority = priority
    ticket.classification_overridden = True
    routing.compute_sla(ticket)
    ticket.sla_reminder_sent_at = None  # new deadline re-arms the 80 % reminder
    _touch_agent(ticket, now)
    add_history(db, ticket, "priority_change", actor=actor, note=f"{old} -> {priority}", now=now)
    db.flush()
    return ticket


def change_department(
    db: Session, ticket: Ticket, dept: Department, actor: User, now: datetime | None = None
) -> Ticket:
    """Re-route (also resolves triage). Re-runs assignee choice, resets escalation, marks override."""
    now = now or utcnow()
    if ticket.status == "closed":
        raise InvalidChange("Ticket is closed")
    if ticket.department_id == dept.id:
        raise InvalidChange("Ticket is already in that department")
    old = db.get(Department, ticket.department_id).code if ticket.department_id else "TRIAGE"
    was_triage = ticket.status == "triage"
    ticket.department_id = dept.id
    ticket.assignee_id = None
    ticket.escalation_level = 0
    ticket.sla_reminder_sent_at = None  # new owner re-arms the 80 % reminder
    ticket.classification_overridden = True
    dept_hist = add_history(db, ticket, "department_change", actor=actor, note=f"{old} -> {dept.code}", now=now)
    db.flush()
    if was_triage:
        transition(db, ticket, "open", actor, note="Routed out of triage", now=now, notify=False)
    route_ticket(db, ticket, now=now)
    _touch_agent(ticket, now)
    # routing rule 3 also applies when a human routes an urgent ticket into a department
    if ticket.priority == "urgent" and dept.lead_user_id and dept.lead_user_id != actor.id:
        lead = db.get(User, dept.lead_user_id)
        if lead is not None and lead.is_active:
            outbox.queue_escalation_email(
                db, ticket, lead, "Urgent ticket routed to your department", now,
                dedupe_key=f"headsup:{ticket.id}:d{dept.id}:u{lead.id}",
            )
    queue_status_update(db, ticket, f"Your request has been routed to {dept.name}.", now, history_id=dept_hist.id)
    db.flush()
    return ticket


def post_reply(
    db: Session, ticket: Ticket, body: str, actor: User, now: datetime | None = None, *, idem: str | None = None
) -> EmailLog | None:
    """Public reply: emails the requester, stamps first response, moves open -> in_progress.

    `idem` is the form's hidden nonce. A repeat submit returns None before anything is written,
    so there is no second email and no second timeline entry.
    """
    now = now or utcnow()
    if ticket.status == "closed":
        raise InvalidChange("Ticket is closed")
    body = (body or "").strip()
    if not body:
        raise InvalidChange("Reply cannot be empty")
    key = f"reply:{ticket.id}:{idem}" if idem else None
    if key is not None and outbox.key_exists(db, key):
        return None
    note = add_history(db, ticket, "note", actor=actor, note=f"Public reply sent to {ticket.requester_email}", now=now)
    db.flush()
    row = outbox.queue_email(
        db, ticket, "agent_reply", ticket.requester_email, "agent_reply",
        {
            "requester_name": ticket.requester_name or ticket.requester_email,
            "agent_name": actor.name,
            "body": body,
        },
        reply=True, in_reply_to=latest_inbound_message_id(db, ticket), now=now,
        dedupe_key=key or f"reply:{ticket.id}:h{note.id}",
    )
    if ticket.first_responded_at is None:
        ticket.first_responded_at = now
    _touch_agent(ticket, now)
    if ticket.status == "open":
        transition(db, ticket, "in_progress", actor, note="First reply sent", now=now, notify=False)
    db.flush()
    return row


def add_note(db: Session, ticket: Ticket, text: str, actor: User, now: datetime | None = None) -> Ticket:
    now = now or utcnow()
    text = (text or "").strip()
    if not text:
        raise InvalidChange("Note cannot be empty")
    _touch_agent(ticket, now)
    add_history(db, ticket, "note", actor=actor, note=f"Internal note: {text}", now=now)
    db.flush()
    return ticket
