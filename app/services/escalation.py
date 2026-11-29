"""Escalation rules E1-E5 (SPEC section 6). `now` is injected so tests drive time.

Every rule is guarded by `escalation_level` / `sla_breached` / the status it changes, so a
second run with the same `now` is a no-op. Tickets in `waiting` are never escalated or
flagged (no clock-pause arithmetic), as are `resolved`/`closed` (except E5, which closes).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from zoneinfo import ZoneInfo

from app import logctx
from app.config import get_settings
from app.db import utcnow
from app.models import Department, Ticket, User
from app.services import outbox, routing, tickets

TRIAGE_ESCALATE_AFTER = timedelta(hours=2)
AUTO_CLOSE_AFTER = timedelta(days=7)  # also the reopen window: a requester reply in it reopens
SLA_REMINDER_FRACTION = 0.8
WORKING = ("open", "in_progress")


def _each(rows):
    """Iterate tickets with `ticket_id`/`ticket` bound in the log context for the loop body."""
    for t in rows:
        with logctx.bind_ticket(t):
            yield t


def _agent_activity(t: Ticket) -> datetime:
    return t.last_agent_activity_at or t.created_at


def _stale_window(priority: str) -> timedelta | None:
    hours = routing.SLA_TABLE[priority][2]
    return timedelta(hours=hours) if hours else None


def _active_admins(db: Session) -> list[User]:
    return list(db.scalars(select(User).where(User.role == "admin", User.is_active.is_(True)).order_by(User.id)))


def _dept_lead(db: Session, t: Ticket) -> User | None:
    dept = db.get(Department, t.department_id) if t.department_id else None
    if dept and dept.lead_user_id:
        lead = db.get(User, dept.lead_user_id)
        if lead and lead.is_active:
            return lead
    return None


def _r1(db: Session, now: datetime) -> int:
    """First-response reminder at 80 % of the SLA window (SPEC 11.8). Runs first."""
    n = 0
    rows = db.scalars(
        select(Ticket).where(
            Ticket.status.in_(WORKING),
            Ticket.department_id.is_not(None),
            Ticket.first_responded_at.is_(None),
            Ticket.first_response_due_at.is_not(None),
            Ticket.sla_reminder_sent_at.is_(None),
            Ticket.escalation_level == 0,
        )
    ).all()
    for t in _each(rows):
        due = t.first_response_due_at
        if not (t.created_at + SLA_REMINDER_FRACTION * (due - t.created_at) <= now < due):
            continue
        recipient = None
        if t.assignee_id:
            a = db.get(User, t.assignee_id)
            if a is not None and a.is_active:
                recipient = a
        if recipient is None:
            recipient = _dept_lead(db, t)
        t.sla_reminder_sent_at = now
        t.updated_at = now
        tickets.add_history(
            db, t, "escalation", actor_label="system",
            note=("First-response reminder (80 % of SLA) sent to " + recipient.name) if recipient
            else "First-response reminder (80 % of SLA): no recipient",
            now=now,
        )
        if recipient is not None:
            due_local = due.astimezone(ZoneInfo(get_settings().DISPLAY_TZ)).strftime("%Y-%m-%d %H:%M")
            outbox.queue_email(
                db, t, "sla_reminder", recipient.email, "sla_reminder",
                {
                    "recipient_name": recipient.name,
                    "ticket_subject": t.subject,
                    "priority": t.priority,
                    "due": due_local,
                    "link": get_settings().BASE_URL.rstrip("/") + f"/tickets/{t.number}",
                },
                dedupe_key=f"sla80:{t.id}:{int(due.timestamp())}:d{t.department_id}", now=now,
            )
        n += 1
    db.flush()
    return n


def _e1(db: Session, now: datetime) -> int:
    n = 0
    rows = db.scalars(
        select(Ticket).where(
            Ticket.priority.in_(("high", "urgent")),
            Ticket.status.in_(WORKING),
            Ticket.escalation_level == 0,
        )
    ).all()
    for t in _each(rows):
        window = _stale_window(t.priority)
        stale = window is not None and now - _agent_activity(t) > window
        overdue = t.sla_due_at is not None and now > t.sla_due_at
        if not (stale or overdue):
            continue
        reason = "No agent activity within the stale window" if stale else "Resolution deadline passed"
        t.escalation_level = 1
        t.last_escalated_at = now
        t.updated_at = now
        lead = _dept_lead(db, t)
        note = f"Escalated to level 1: {reason}"
        if lead is not None and t.assignee_id != lead.id:
            t.assignee_id = lead.id
            note += f"; reassigned to {lead.name}"
        tickets.add_history(db, t, "escalation", actor_label="system", note=note, now=now)
        if lead is not None:
            outbox.queue_escalation_email(
                db, t, lead, f"Escalation level 1: {reason}", now,
                dedupe_key=f"esc:{t.id}:E1:L1:d{t.department_id or 0}:u{lead.id}",
            )
        n += 1
    db.flush()
    return n


def _e2(db: Session, now: datetime) -> int:
    n = 0
    admins = _active_admins(db)
    rows = db.scalars(
        select(Ticket).where(Ticket.escalation_level == 1, Ticket.status.in_(WORKING))
    ).all()
    for t in _each(rows):
        window = _stale_window(t.priority)
        if window is None:
            continue
        last = max(x for x in (t.last_escalated_at, _agent_activity(t)) if x is not None)
        if now - last <= window:
            continue
        t.escalation_level = 2
        t.last_escalated_at = now
        t.updated_at = now
        tickets.add_history(
            db, t, "escalation", actor_label="system",
            note="Escalated to level 2: still no agent activity after level 1; admins notified", now=now,
        )
        for admin in admins:
            outbox.queue_escalation_email(
                db, t, admin, "Escalation level 2: no agent activity after level 1", now,
                dedupe_key=f"esc:{t.id}:E2:L2:d{t.department_id or 0}:u{admin.id}",
            )
        n += 1
    db.flush()
    return n


def _e3(db: Session, now: datetime) -> int:
    n = 0
    rows = db.scalars(
        select(Ticket).where(
            Ticket.status.in_(("triage", "open", "in_progress")),
            Ticket.sla_breached.is_(False),
            Ticket.sla_due_at.is_not(None),
        )
    ).all()
    for t in _each(rows):
        if now > t.sla_due_at:
            t.sla_breached = True
            t.updated_at = now
            tickets.add_history(
                db, t, "escalation", actor_label="system", note="SLA breached: resolution deadline passed", now=now
            )
            n += 1
    db.flush()
    return n


def _e4(db: Session, now: datetime) -> int:
    n = 0
    admins = _active_admins(db)
    rows = db.scalars(select(Ticket).where(Ticket.status == "triage", Ticket.escalation_level == 0)).all()
    for t in _each(rows):
        # 2 h, or the priority's stale window when that is shorter (urgent: 1 h)
        limit = min(TRIAGE_ESCALATE_AFTER, _stale_window(t.priority) or TRIAGE_ESCALATE_AFTER)
        if now - t.created_at <= limit:
            continue
        hours = int(limit.total_seconds() // 3600)
        after = f"after {hours} hour{'s' if hours != 1 else ''}"
        t.escalation_level = 1
        t.last_escalated_at = now
        t.updated_at = now
        tickets.add_history(
            db, t, "escalation", actor_label="system",
            note=f"Escalated: still in triage {after}; admins notified", now=now,
        )
        for admin in admins:
            outbox.queue_escalation_email(
                db, t, admin, f"Still waiting in the triage queue {after}", now,
                dedupe_key=f"esc:{t.id}:E4:L1:d0:u{admin.id}",
            )
        n += 1
    db.flush()
    return n


def _e5(db: Session, now: datetime) -> int:
    n = 0
    rows = db.scalars(select(Ticket).where(Ticket.status == "resolved", Ticket.resolved_at.is_not(None))).all()
    for t in _each(rows):
        if now - t.resolved_at > AUTO_CLOSE_AFTER:
            tickets.transition(db, t, "closed", actor_label="system", note="Auto-closed 7 days after resolution", now=now)
            n += 1
    db.flush()
    return n


def run_escalations(db: Session, now: datetime | None = None) -> dict[str, int]:
    """Apply E1-E5 and commit. Returns how many tickets each rule touched."""
    now = now or utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    counts = {
        "R1": _r1(db, now),
        "E1": _e1(db, now),
        "E2": _e2(db, now),
        "E3": _e3(db, now),
        "E4": _e4(db, now),
        "E5": _e5(db, now),
    }
    db.commit()
    return counts
