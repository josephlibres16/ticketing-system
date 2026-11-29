from datetime import timedelta

from sqlalchemy import select

from app.models import EmailLog, Ticket, TicketStatusHistory, User
from app.services import escalation, tickets
from tests.conftest import make_ticket

ZERO = {"R1": 0, "E1": 0, "E2": 0, "E3": 0, "E4": 0, "E5": 0}


def esc_emails(db, ticket):
    return db.scalars(
        select(EmailLog).where(EmailLog.ticket_id == ticket.id, EmailLog.kind == "escalation").order_by(EmailLog.id)
    ).all()


def esc_history(db, ticket):
    return db.scalars(
        select(TicketStatusHistory).where(
            TicketStatusHistory.ticket_id == ticket.id, TicketStatusHistory.event_type == "escalation"
        )
    ).all()


def user(db, email):
    return db.scalar(select(User).where(User.email == email))


def test_e1_stale_high_ticket_goes_to_lead_once(db):
    t = make_ticket(db, "IT", priority="high")
    lead = user(db, "it.lead@example.com")
    assert t.assignee_id != lead.id
    now = t.created_at + timedelta(hours=5)  # stale window for high is 4 h
    r = escalation.run_escalations(db, now)
    assert r["E1"] == 1
    db.refresh(t)
    assert t.escalation_level == 1 and t.assignee_id == lead.id and t.last_escalated_at == now
    mails = esc_emails(db, t)
    assert len(mails) == 1 and mails[0].to_addr == lead.email and mails[0].status == "queued"
    assert t.number in mails[0].subject and f"/tickets/{t.number}" in mails[0].body_text
    assert len(esc_history(db, t)) == 1
    # second run: nothing changes
    assert escalation.run_escalations(db, now) == ZERO
    assert len(esc_emails(db, t)) == 1 and len(esc_history(db, t)) == 1


def test_e1_overdue_even_with_recent_agent_activity(db):
    t = make_ticket(db, "IT", priority="urgent")
    now = t.created_at + timedelta(hours=5)  # past the 4 h resolution deadline
    t.last_agent_activity_at = now - timedelta(minutes=10)
    db.commit()
    r = escalation.run_escalations(db, now)
    assert r["E1"] == 1
    db.refresh(t)
    assert t.escalation_level == 1


def test_e1_not_for_fresh_medium_or_waiting(db):
    fresh = make_ticket(db, "IT", priority="high")
    medium = make_ticket(db, "IT", priority="medium")
    waiting = make_ticket(db, "HR", priority="high")
    tickets.transition(db, waiting, "waiting", user(db, "hr.agent1@example.com"))
    db.commit()
    now = fresh.created_at + timedelta(hours=2)
    assert escalation.run_escalations(db, now) == ZERO
    # far in the future: medium is only SLA-flagged (E3), the waiting ticket is skipped entirely
    later = fresh.created_at + timedelta(days=10)
    r = escalation.run_escalations(db, later)
    for t in (fresh, medium, waiting):
        db.refresh(t)
    assert medium.escalation_level == 0 and medium.sla_breached is True
    assert waiting.escalation_level == 0 and waiting.sla_breached is False
    assert fresh.escalation_level == 1
    assert r["E1"] == 1  # only the open high ticket


def test_e1_lead_already_assignee_keeps_assignment(db):
    t = make_ticket(db, "IT", priority="high")
    lead = user(db, "it.lead@example.com")
    t.assignee_id = lead.id
    db.commit()
    escalation.run_escalations(db, t.created_at + timedelta(hours=5))
    db.refresh(t)
    assert t.assignee_id == lead.id and t.escalation_level == 1
    assert "reassigned" not in esc_history(db, t)[0].note


def test_e2_second_level_emails_admins_once(db):
    t = make_ticket(db, "IT", priority="high")
    t1 = t.created_at + timedelta(hours=5)
    escalation.run_escalations(db, t1)
    # within the stale window since level 1: nothing
    assert escalation.run_escalations(db, t1 + timedelta(hours=3))["E2"] == 0
    t2 = t1 + timedelta(hours=5)
    r = escalation.run_escalations(db, t2)
    assert r["E2"] == 1 and r["E1"] == 0
    db.refresh(t)
    assert t.escalation_level == 2
    admin_mails = [m for m in esc_emails(db, t) if m.to_addr == "admin@example.com"]
    assert len(admin_mails) == 1
    assert escalation.run_escalations(db, t2) == {**ZERO}
    assert len([m for m in esc_emails(db, t) if m.to_addr == "admin@example.com"]) == 1


def test_e2_agent_activity_resets_the_clock(db):
    t = make_ticket(db, "IT", priority="high")
    t1 = t.created_at + timedelta(hours=5)
    escalation.run_escalations(db, t1)
    db.refresh(t)
    t.last_agent_activity_at = t1 + timedelta(hours=4)
    db.commit()
    assert escalation.run_escalations(db, t1 + timedelta(hours=6))["E2"] == 0


def test_e3_sla_breach_flag_once_no_email(db):
    t = make_ticket(db, "FIN", priority="medium")
    assert escalation.run_escalations(db, t.created_at + timedelta(hours=71)) == ZERO
    now = t.created_at + timedelta(hours=73)
    r = escalation.run_escalations(db, now)
    assert r["E3"] == 1 and r["E1"] == 0
    db.refresh(t)
    assert t.sla_breached is True and esc_emails(db, t) == []
    assert len(esc_history(db, t)) == 1
    assert escalation.run_escalations(db, now) == ZERO


def test_e4_triage_after_two_hours_emails_admins_once(db):
    t = make_ticket(db, "IT", confidence=0.3)
    assert t.status == "triage"
    assert escalation.run_escalations(db, t.created_at + timedelta(hours=1, minutes=59)) == ZERO
    now = t.created_at + timedelta(hours=2, minutes=1)
    r = escalation.run_escalations(db, now)
    assert r["E4"] == 1
    db.refresh(t)
    assert t.escalation_level == 1 and t.status == "triage"
    mails = esc_emails(db, t)
    assert [m.to_addr for m in mails] == ["admin@example.com"]
    assert escalation.run_escalations(db, now) == ZERO
    assert len(esc_emails(db, t)) == 1


def test_e5_auto_close_resolved_after_7_days(db):
    t = make_ticket(db, "IT", priority="medium")
    agent = user(db, "it.agent1@example.com")
    tickets.transition(db, t, "resolved", agent)
    db.commit()
    before = db.query(EmailLog).filter(EmailLog.ticket_id == t.id).count()
    assert t.resolved_at is not None
    assert escalation.run_escalations(db, t.resolved_at + timedelta(days=7) - timedelta(minutes=1))["E5"] == 0
    now = t.resolved_at + timedelta(days=7, minutes=1)
    r = escalation.run_escalations(db, now)
    assert r["E5"] == 1
    db.refresh(t)
    assert t.status == "closed" and t.closed_at == now
    assert db.query(EmailLog).filter(EmailLog.ticket_id == t.id).count() == before  # closing sends nothing
    assert escalation.run_escalations(db, now)["E5"] == 0


def test_resolved_ticket_is_not_escalated_or_flagged(db):
    t = make_ticket(db, "IT", priority="high")
    tickets.transition(db, t, "resolved", user(db, "it.agent1@example.com"))
    db.commit()
    r = escalation.run_escalations(db, t.created_at + timedelta(hours=40))
    assert r["E1"] == r["E2"] == r["E3"] == 0
    db.refresh(t)
    assert t.escalation_level == 0 and t.sla_breached is False


def test_naive_now_is_treated_as_utc(db):
    t = make_ticket(db, "IT", priority="high")
    now = (t.created_at + timedelta(hours=5)).replace(tzinfo=None)
    assert escalation.run_escalations(db, now)["E1"] == 1
