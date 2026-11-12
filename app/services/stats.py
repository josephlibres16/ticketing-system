"""Dashboard aggregates (SPEC section 7): counts, overdue/escalated, average times,
AI routing accuracy and a 7-day created-vs-resolved series, all within the user's scope."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.models import PRIORITIES, TICKET_STATUSES, Department, Ticket, TicketStatusHistory, User
from app.security import ticket_scope

ACTIVE = ("triage", "open", "in_progress", "waiting")
TREND_DAYS = 7


def _hours(delta: timedelta) -> float:
    return delta.total_seconds() / 3600


def _avg_hours(pairs: list[tuple[datetime, datetime]]) -> float | None:
    vals = [_hours(end - start) for start, end in pairs if start and end and end >= start]
    return round(sum(vals) / len(vals), 1) if vals else None


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def daily_series(
    created: list[datetime], resolved: list[datetime], now: datetime, tz_name: str, days: int = TREND_DAYS
) -> list[dict]:
    """Oldest-to-newest list of {day, label, created, resolved} for the last `days` local dates."""
    tz = ZoneInfo(tz_name)
    today = _aware(now).astimezone(tz).date()
    window: list[date] = [today - timedelta(days=i) for i in range(days - 1, -1, -1)]
    rows = {d: {"day": d.isoformat(), "label": d.strftime("%a %d"), "created": 0, "resolved": 0} for d in window}
    for key, stamps in (("created", created), ("resolved", resolved)):
        for ts in stamps:
            if ts is None:
                continue
            d = _aware(ts).astimezone(tz).date()
            if d in rows:
                rows[d][key] += 1
    return [rows[d] for d in window]


def dashboard_counts(
    db: Session, user: User, dept_code: str | None = None, now: datetime | None = None
) -> dict:
    """All dashboard numbers within the user's scope.

    `dept_code` narrows the view (the admin department switcher); unknown codes are ignored.
    """
    now = now or utcnow()
    settings = get_settings()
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

    # overdue / escalated: active tickets only
    overdue = escalated = 0
    for breached, due, level in db.execute(
        select(Ticket.sla_breached, Ticket.sla_due_at, Ticket.escalation_level).where(
            *conds, Ticket.status.in_(ACTIVE)
        )
    ):
        if breached or (due is not None and _aware(due) < now):
            overdue += 1
        if level and level > 0:
            escalated += 1

    first_pairs = [
        (c, f)
        for c, f in db.execute(
            select(Ticket.created_at, Ticket.first_responded_at).where(*conds, Ticket.first_responded_at.is_not(None))
        )
    ]
    res_pairs = [
        (c, r)
        for c, r in db.execute(select(Ticket.created_at, Ticket.resolved_at).where(*conds, Ticket.resolved_at.is_not(None)))
    ]

    # AI routing accuracy: LLM-classified tickets that were routed automatically (not triaged
    # first) and still sit in the department the classifier picked. Department only: a priority
    # change also sets classification_overridden, but it says nothing about routing.
    triaged_ids = select(TicketStatusHistory.ticket_id).where(
        TicketStatusHistory.event_type == "department_change", TicketStatusHistory.note.like("TRIAGE ->%")
    )
    ai_rows = db.execute(
        select(Ticket.predicted_department_code, Department.code)
        .join(Department, Department.id == Ticket.department_id)
        .where(
            *conds,
            Ticket.classifier_source == "llm",
            Ticket.status != "triage",
            Ticket.id.not_in(triaged_ids),
        )
    ).all()
    ai_total = len(ai_rows)
    ai_kept = sum(1 for predicted, current in ai_rows if predicted == current)
    routing_accuracy = {
        "total": ai_total,
        "kept": ai_kept,
        "percent": round(100 * ai_kept / ai_total) if ai_total else None,
        "display": f"{round(100 * ai_kept / ai_total)}%" if ai_total else "n/a",
    }

    # 7-day trend, bucketed by local (DISPLAY_TZ) date
    since = now - timedelta(days=TREND_DAYS + 1)
    created = [c for (c,) in db.execute(select(Ticket.created_at).where(*conds, Ticket.created_at >= since))]
    resolved = [r for (r,) in db.execute(select(Ticket.resolved_at).where(*conds, Ticket.resolved_at >= since))]
    daily = daily_series(created, resolved, now, settings.DISPLAY_TZ)

    return {
        "by_status": by_status,
        "by_priority": by_priority,
        "total": sum(by_status.values()),
        "selected_dept": selected,
        "overdue": overdue,
        "escalated": escalated,
        "avg_first_response_hours": _avg_hours(first_pairs),
        "avg_resolution_hours": _avg_hours(res_pairs),
        "routing_accuracy": routing_accuracy,
        "daily": daily,
        "daily_max": max([1] + [max(d["created"], d["resolved"]) for d in daily]),
    }
