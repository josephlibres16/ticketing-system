"""Dashboard aggregates. Day 2: counts only (full stats arrive on Day 4)."""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import PRIORITIES, TICKET_STATUSES, Department, Ticket, User
from app.security import ticket_scope

ACTIVE = ("triage", "open", "in_progress", "waiting")


def dashboard_counts(db: Session, user: User, dept_code: str | None = None) -> dict:
    """Counts by status and (active tickets) by priority, within the user's scope.

    `dept_code` narrows the view (the admin department switcher); unknown codes are ignored.
    """
    conds = [ticket_scope(user)]
    selected = None
    if dept_code:
        dept = db.scalar(select(Department).where(Department.code == dept_code.upper()))
        if dept:
            selected = dept.code
            conds.append(Ticket.department_id == dept.id)

    by_status = dict.fromkeys(TICKET_STATUSES, 0)
    for status, n in db.execute(select(Ticket.status, func.count()).where(*conds).group_by(Ticket.status)):
        by_status[status] = n

    by_priority = dict.fromkeys(PRIORITIES, 0)
    for prio, n in db.execute(
        select(Ticket.priority, func.count()).where(*conds, Ticket.status.in_(ACTIVE)).group_by(Ticket.priority)
    ):
        by_priority[prio] = n

    return {
        "by_status": by_status,
        "by_priority": by_priority,
        "total": sum(by_status.values()),
        "selected_dept": selected,
    }
