from datetime import datetime, timezone

import pytest

from app.classifier.policy import Decision
from app.models import TicketStatusHistory, User
from app.services import tickets
from app.services.tickets import ALLOWED_TRANSITIONS, InvalidTransition, next_ticket_number
from tests.fakes import make_classification


def new_ticket(db, dept="IT", priority="medium", now=None):
    d = Decision(department_code=dept, priority=priority, confidence=0.9, needs_triage=dept is None, triage_reason=None)
    return tickets.create_ticket(
        db, requester_email="A@Example.com", requester_name="A", subject="s", body="b",
        classification=make_classification(dept or "UNCLEAR"), decision=d, now=now,
    )


def test_number_format_and_increment(db):
    now = datetime(2026, 3, 1, tzinfo=timezone.utc)
    assert next_ticket_number(db, now) == "TKT-2026-00001"
    assert next_ticket_number(db, now) == "TKT-2026-00002"


def test_number_year_rollover_uses_manila_time(db):
    # 2026-12-31 17:00 UTC is already 2027-01-01 in Manila
    assert next_ticket_number(db, datetime(2026, 12, 31, 17, tzinfo=timezone.utc)) == "TKT-2027-00001"
    assert next_ticket_number(db, datetime(2026, 12, 31, 15, tzinfo=timezone.utc)) == "TKT-2026-00001"


def test_create_lowercases_requester_and_triage(db):
    t = new_ticket(db, dept=None)
    assert t.requester_email == "a@example.com"
    assert t.status == "triage" and t.department_id is None and t.assignee_id is None


@pytest.mark.parametrize("frm,to", [
    ("triage", "open"), ("open", "in_progress"), ("open", "waiting"), ("open", "resolved"),
    ("in_progress", "waiting"), ("in_progress", "resolved"), ("in_progress", "open"),
    ("waiting", "in_progress"), ("waiting", "resolved"), ("resolved", "open"), ("resolved", "closed"),
])
def test_allowed_transitions(db, frm, to):
    t = new_ticket(db)
    t.status = frm
    tickets.transition(db, t, to)
    assert t.status == to


@pytest.mark.parametrize("frm,to", [
    ("triage", "resolved"), ("open", "closed"), ("open", "triage"), ("waiting", "open"),
    ("closed", "open"), ("closed", "resolved"), ("resolved", "in_progress"),
])
def test_rejected_transitions(db, frm, to):
    t = new_ticket(db)
    t.status = frm
    with pytest.raises(InvalidTransition):
        tickets.transition(db, t, to)
    assert t.status == frm


def test_transition_table_covers_all_statuses():
    assert set(ALLOWED_TRANSITIONS) == {"triage", "open", "in_progress", "waiting", "resolved", "closed"}
    assert ALLOWED_TRANSITIONS["closed"] == set()


def test_transition_side_effects(db):
    t = new_ticket(db)
    agent = db.query(User).filter_by(role="agent").first()
    now = datetime(2026, 5, 1, 10, tzinfo=timezone.utc)
    tickets.transition(db, t, "resolved", actor=agent, now=now)
    assert t.resolved_at == now and t.last_agent_activity_at == now
    h = db.query(TicketStatusHistory).filter_by(event_type="status_change").one()
    assert (h.from_status, h.to_status, h.actor_label) == ("open", "resolved", agent.name)
    tickets.transition(db, t, "closed", now=now)
    assert t.closed_at == now
    tickets.transition  # noqa
