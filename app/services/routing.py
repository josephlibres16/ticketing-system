"""Assignee choice and SLA computation (SPEC section 6)."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Department, Ticket, User

# priority -> (first response hours, resolution hours, stale window hours or None)
SLA_TABLE: dict[str, tuple[int, int, int | None]] = {
    "urgent": (1, 4, 1),
    "high": (4, 24, 4),
    "medium": (24, 72, None),
    "low": (48, 120, None),
}

ACTIVE_STATUSES = ("open", "in_progress", "waiting")


def first_response_hours(priority: str) -> int:
    return SLA_TABLE[priority][0]


def compute_sla(ticket: Ticket) -> None:
    """Set first-response and resolution deadlines from created_at."""
    fr, res, _ = SLA_TABLE[ticket.priority]
    ticket.first_response_due_at = ticket.created_at + timedelta(hours=fr)
    ticket.sla_due_at = ticket.created_at + timedelta(hours=res)


def pick_assignee(db: Session, department_id: int) -> User | None:
    """Active agent with fewest open/in_progress/waiting tickets (tie -> lowest id),
    else the department lead, else None."""
    agents = db.scalars(
        select(User)
        .where(User.department_id == department_id, User.role == "agent", User.is_active.is_(True))
        .order_by(User.id)
    ).all()
    if agents:
        loads = dict(
            db.execute(
                select(Ticket.assignee_id, func.count(Ticket.id))
                .where(
                    Ticket.assignee_id.in_([a.id for a in agents]),
                    Ticket.status.in_(ACTIVE_STATUSES),
                )
                .group_by(Ticket.assignee_id)
            ).all()
        )
        return min(agents, key=lambda a: (loads.get(a.id, 0), a.id))
    dept = db.get(Department, department_id)
    if dept and dept.lead_user_id:
        lead = db.get(User, dept.lead_user_id)
        if lead and lead.is_active:
            return lead
    return None
