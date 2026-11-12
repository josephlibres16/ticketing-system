from datetime import datetime, timedelta, timezone

import pytest

from app.models import Department, Ticket, User
from app.services import routing
from app.services.routing import SLA_TABLE, compute_sla, pick_assignee
from tests.test_tickets import new_ticket


def dept(db, code="IT"):
    return db.query(Department).filter_by(code=code).one()


def test_first_ticket_goes_to_lowest_id_agent(db):
    t = new_ticket(db)
    agents = db.query(User).filter_by(role="agent", department_id=dept(db).id).order_by(User.id).all()
    assert t.assignee_id == agents[0].id


def test_least_loaded_agent_wins(db):
    t1 = new_ticket(db)
    t2 = new_ticket(db)
    assert t1.assignee_id != t2.assignee_id
    t3 = new_ticket(db)
    assert t3.assignee_id == t1.assignee_id  # tie again -> lowest id
    # resolved tickets do not count toward load
    t1.status = "resolved"
    t3.status = "resolved"
    db.flush()
    assert pick_assignee(db, dept(db).id).id == t1.assignee_id


def test_inactive_agents_skipped(db):
    d = dept(db)
    agents = db.query(User).filter_by(role="agent", department_id=d.id).order_by(User.id).all()
    agents[0].is_active = False
    db.flush()
    assert pick_assignee(db, d.id).id == agents[1].id


def test_lead_fallback_then_none(db):
    d = dept(db)
    for a in db.query(User).filter_by(role="agent", department_id=d.id):
        a.is_active = False
    db.flush()
    assert pick_assignee(db, d.id).id == d.lead_user_id
    db.get(User, d.lead_user_id).is_active = False
    db.flush()
    assert pick_assignee(db, d.id) is None
    d.lead_user_id = None
    db.flush()
    assert pick_assignee(db, d.id) is None


def test_triage_ticket_has_no_assignee_but_has_sla(db):
    t = new_ticket(db, dept=None)
    assert t.assignee_id is None and t.sla_due_at is not None


@pytest.mark.parametrize("prio,fr,res", [("urgent", 1, 4), ("high", 4, 24), ("medium", 24, 72), ("low", 48, 120)])
def test_sla_hours(db, prio, fr, res):
    now = datetime(2026, 11, 13, 1, tzinfo=timezone.utc)
    t = new_ticket(db, priority=prio, now=now)
    assert t.first_response_due_at == now + timedelta(hours=fr)
    assert t.sla_due_at == now + timedelta(hours=res)
    assert routing.first_response_hours(prio) == fr


def test_priority_change_recomputes_from_created_at(db):
    now = datetime(2026, 11, 13, 1, tzinfo=timezone.utc)
    t = new_ticket(db, priority="low", now=now)
    t.priority = "urgent"
    compute_sla(t)
    assert t.sla_due_at == now + timedelta(hours=4)


def test_stale_windows():
    assert SLA_TABLE["urgent"][2] == 1 and SLA_TABLE["high"][2] == 4
    assert SLA_TABLE["medium"][2] is None and SLA_TABLE["low"][2] is None
