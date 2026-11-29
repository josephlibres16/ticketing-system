"""R1 first-response reminder at 80 % (SPEC 11.8), E5 7-day window and reopen behaviour (11.7)."""
import json
import logging
from datetime import timedelta

from sqlalchemy import select

from app.models import Department, EmailLog, TicketStatusHistory, TriageLog, User
from app.services import escalation, intake, tickets
from tests.conftest import make_eml, make_ticket
from tests.fakes import FakeClassifier, make_classification


def user(db, email):
    return db.scalar(select(User).where(User.email == email))


def reminders(db, t):
    db.expire_all()
    return db.scalars(
        select(EmailLog).where(EmailLog.ticket_id == t.id, EmailLog.kind == "sla_reminder")
    ).all()


def test_reminder_fires_once_at_80_percent_not_before_nor_after_due(db):
    t = make_ticket(db, "IT", priority="medium")  # first response due 24 h, 80 % = 19 h 12 min
    assert escalation.run_escalations(db, t.created_at + timedelta(hours=19, minutes=11))["R1"] == 0
    now = t.created_at + timedelta(hours=19, minutes=13)
    assert escalation.run_escalations(db, now)["R1"] == 1
    db.refresh(t)
    assert t.sla_reminder_sent_at == now
    (mail,) = reminders(db, t)
    assert mail.dedupe_key.startswith(f"sla80:{t.id}:") and "80%" in mail.body_text
    assert "$" not in mail.body_text
    assert escalation.run_escalations(db, now + timedelta(minutes=5))["R1"] == 0
    assert len(reminders(db, t)) == 1


def test_no_reminder_after_due(db):
    t = make_ticket(db, "IT", priority="medium")
    assert escalation.run_escalations(db, t.created_at + timedelta(hours=24, minutes=1))["R1"] == 0
    assert not reminders(db, t)


def test_recipient_assignee_then_lead_then_nobody(db):
    t = make_ticket(db, "IT", priority="medium")
    agent = db.get(User, t.assignee_id)
    escalation.run_escalations(db, t.created_at + timedelta(hours=20))
    assert reminders(db, t)[0].to_addr == agent.email

    t2 = make_ticket(db, "IT", priority="medium")
    db.get(User, t2.assignee_id).is_active = False
    db.commit()
    escalation.run_escalations(db, t2.created_at + timedelta(hours=20))
    assert reminders(db, t2)[0].to_addr == user(db, "it.lead@example.com").email

    t3 = make_ticket(db, "IT", priority="medium")
    db.get(User, t3.assignee_id).is_active = False
    user(db, "it.lead@example.com").is_active = False
    db.commit()
    escalation.run_escalations(db, t3.created_at + timedelta(hours=20))
    db.refresh(t3)
    assert t3.sla_reminder_sent_at is not None and not reminders(db, t3)
    notes = [h.note for h in db.scalars(select(TicketStatusHistory).where(TicketStatusHistory.ticket_id == t3.id))]
    assert any("no recipient" in (n or "") for n in notes)


def test_skips_waiting_triage_resolved_and_responded(db):
    agent = user(db, "it.agent1@example.com")
    waiting = make_ticket(db, "IT", priority="medium")
    tickets.transition(db, waiting, "waiting", agent)
    resolved = make_ticket(db, "IT", priority="medium")
    tickets.transition(db, resolved, "resolved", agent)
    responded = make_ticket(db, "IT", priority="medium")
    responded.first_responded_at = responded.created_at + timedelta(hours=1)
    triage = make_ticket(db, "IT", confidence=0.2, priority="medium")
    assert triage.status == "triage"
    db.commit()
    now = max(t.created_at for t in (waiting, resolved, responded, triage)) + timedelta(hours=20)
    assert escalation.run_escalations(db, now)["R1"] == 0


def test_rearms_after_priority_change(db):
    t = make_ticket(db, "IT", priority="medium")
    agent = user(db, "it.agent1@example.com")
    now = t.created_at + timedelta(hours=20)
    escalation.run_escalations(db, now)
    db.refresh(t)
    assert t.sla_reminder_sent_at is not None
    tickets.set_priority(db, t, "low", agent, now=now)  # new deadline (48 h)
    db.commit()
    assert t.sla_reminder_sent_at is None
    escalation.run_escalations(db, t.created_at + timedelta(hours=39))
    assert len(reminders(db, t)) == 2


def test_rearms_after_department_change(db):
    t = make_ticket(db, "IT", priority="medium")
    escalation.run_escalations(db, t.created_at + timedelta(hours=20))
    db.refresh(t)
    assert t.sla_reminder_sent_at is not None
    hr = db.scalar(select(Department).where(Department.code == "HR"))
    tickets.change_department(db, t, hr, user(db, "it.lead@example.com"))
    db.commit()
    assert t.sla_reminder_sent_at is None


def test_escalation_loop_binds_ticket_in_log_context(db):
    from app import logctx

    seen = []
    t = make_ticket(db, "IT", priority="high")
    orig = escalation.tickets.add_history

    def spy(*a, **k):
        seen.append(logctx.current().get("ticket"))
        return orig(*a, **k)

    escalation.tickets.add_history = spy
    try:
        escalation.run_escalations(db, t.created_at + timedelta(hours=5))
    finally:
        escalation.tickets.add_history = orig
    assert t.number in seen and "ticket" not in logctx.current()


def test_intake_binds_ticket_and_logs_one_line(db, caplog):
    from app import logctx

    with caplog.at_level(logging.INFO, logger="app.intake"):
        res = intake.process_inbound(db, make_eml(msg_id="<bind@x>"), FakeClassifier(make_classification("IT", 0.95)))
    assert res.ticket is not None
    assert "ticket" not in logctx.current()  # reset afterwards
    assert len([r for r in caplog.records if getattr(r, "event", None) == "intake"]) == 1


# ------------------------------------------------------------------ 7 day window
def _resolved(db):
    t = make_ticket(db, "IT", priority="medium")
    tickets.transition(db, t, "resolved", user(db, "it.agent1@example.com"))
    db.commit()
    return t


def test_resolved_status_update_mentions_seven_days(db):
    t = _resolved(db)
    mail = db.scalars(
        select(EmailLog).where(EmailLog.ticket_id == t.id, EmailLog.kind == "status_update")
    ).all()[-1]
    assert "Reply within 7 days to reopen" in mail.body_text
    assert "$" not in mail.body_text


def test_reply_on_day_6_reopens_and_day_8_creates_followup(db):
    t = _resolved(db)
    r = intake.process_inbound(
        db, make_eml(subject=f"Re: [{t.number}] x", frm=f"Req <{t.requester_email}>", msg_id="<d6@x>"),
        FakeClassifier(), now=t.resolved_at + timedelta(days=6),
    )
    assert r.action == "threaded"
    db.refresh(t)
    assert t.status == "open"

    t2 = _resolved(db)
    escalation.run_escalations(db, t2.resolved_at + timedelta(days=8))
    db.refresh(t2)
    assert t2.status == "closed"
    r = intake.process_inbound(
        db, make_eml(subject=f"Re: [{t2.number}] x", frm=f"Req <{t2.requester_email}>", msg_id="<d8@x>"),
        FakeClassifier(make_classification("IT", 0.95)), now=t2.resolved_at + timedelta(days=8, minutes=1),
    )
    assert r.action == "created" and r.ticket.id != t2.id
    assert r.ticket.body_text.startswith(f"Follow-up to {t2.number}")


def test_triage_log_written_without_email_text(db):
    res = intake.process_inbound(
        db, make_eml(msg_id="<tl@x>", body="very secret body text here ok"),
        FakeClassifier(make_classification("IT", 0.95)),
    )
    row = db.scalar(select(TriageLog))
    assert row.ticket_id == res.ticket.id and row.source == "llm"
    dumped = json.dumps({c.name: str(getattr(row, c.name)) for c in TriageLog.__table__.columns})
    assert "secret body" not in dumped and len(row.input_hash) == 64
    assert row.final_department == "IT" and row.needs_triage is False
