from datetime import timedelta

from sqlalchemy import select

from app.db import utcnow
from app.mail.base import RawInbound
from app.models import Department, EmailLog, Ticket, TicketStatusHistory
from app.services import intake, outbox, tickets
from tests.conftest import make_eml
from tests.fakes import FakeClassifier, make_classification


def run(db, raw, classifier, gateway):
    return intake.process_inbound(db, raw, classifier, gateway)


def test_create_routed_ticket(db, classifier, gateway):
    res = run(db, make_eml(), classifier, gateway)
    assert res.action == "created"
    t = res.ticket
    assert t.number.startswith("TKT-") and t.status == "open"
    dept = db.get(Department, t.department_id)
    assert dept.code == "IT"
    assert t.assignee_id is not None
    assert t.requester_email == "alice@example.com"
    assert t.classifier_confidence == 0.95 and t.predicted_department_code == "IT"
    assert t.first_response_due_at and t.sla_due_at
    assert len(classifier.calls) == 1
    kinds = [h.event_type for h in db.scalars(select(TicketStatusHistory))]
    assert "created" in kinds and "assignment" in kinds


def test_auto_reply_queued_with_number_in_subject(db, classifier, gateway):
    t = run(db, make_eml(subject="Printer broken"), classifier, gateway).ticket
    rows = db.scalars(select(EmailLog).where(EmailLog.direction == "outbound")).all()
    assert len(rows) == 1
    r = rows[0]
    assert r.kind == "auto_reply" and r.status == "queued" and r.to_addr == "alice@example.com"
    assert r.subject == f"[{t.number}] Printer broken"
    assert t.number in r.body_text
    assert r.in_reply_to == "m1@example.com"
    assert outbox.send_pending(db, gateway) == 1
    assert gateway.sent[0].subject == r.subject and gateway.sent[0].auto_submitted
    db.refresh(r)
    assert r.status == "sent" and r.message_id


def test_duplicate_is_noop(db, classifier, gateway):
    raw = make_eml()
    run(db, raw, classifier, gateway)
    res = run(db, raw, classifier, gateway)
    assert res.action == "duplicate" and res.ticket is not None
    assert db.query(Ticket).count() == 1
    assert db.query(EmailLog).filter_by(direction="outbound").count() == 1
    assert len(classifier.calls) == 1


def test_duplicate_by_gmail_id(db, classifier, gateway):
    run(db, RawInbound(make_eml(msg_id="<a@x>"), gmail_id="g1"), classifier, gateway)
    res = run(db, RawInbound(make_eml(msg_id="<b@x>"), gmail_id="g1"), classifier, gateway)
    assert res.action == "duplicate"


def test_low_confidence_goes_to_triage(db, gateway):
    c = FakeClassifier(make_classification("IT", 0.55, reasoning="could be HR"))
    t = run(db, make_eml(), c, gateway).ticket
    assert t.status == "triage" and t.department_id is None and t.assignee_id is None
    assert t.predicted_department_code == "IT"
    assert "Needs triage" in t.classifier_reasoning
    # auto-reply still queued
    assert db.query(EmailLog).filter_by(direction="outbound", kind="auto_reply").count() == 1


def test_unclear_triage(db, gateway):
    c = FakeClassifier(make_classification("UNCLEAR", 0.4))
    t = run(db, make_eml(), c, gateway).ticket
    assert t.status == "triage" and t.department_id is None


def test_ignored_auto_submitted(db, classifier, gateway):
    res = run(db, make_eml(extra_headers={"Auto-Submitted": "auto-replied"}), classifier, gateway)
    assert res.action == "ignored" and res.ticket is None
    log = db.scalar(select(EmailLog))
    assert log.kind == "ignored" and log.status == "ignored"
    assert db.query(Ticket).count() == 0 and not classifier.calls
    assert run(db, make_eml(extra_headers={"Auto-Submitted": "auto-replied"}), classifier, gateway).action == "duplicate"


def test_auto_submitted_no_is_not_ignored(db, classifier, gateway):
    assert run(db, make_eml(extra_headers={"Auto-Submitted": "no"}), classifier, gateway).action == "created"


def test_ignore_rules_other(db, classifier, gateway):
    cases = [
        make_eml(frm="helpdesk@example.com", msg_id="<s1@x>"),
        make_eml(frm="noreply@corp.com", msg_id="<s2@x>"),
        make_eml(frm="MAILER-DAEMON@corp.com", msg_id="<s3@x>"),
        make_eml(msg_id="<s4@x>", extra_headers={"Precedence": "bulk"}),
    ]
    assert [run(db, c, classifier, gateway).action for c in cases] == ["ignored"] * 4


def test_threaded_by_subject_number(db, classifier, gateway):
    t = run(db, make_eml(msg_id="<first@x>"), classifier, gateway).ticket
    reply = make_eml(subject=f"Re: [{t.number}] Hello there", body="More info", msg_id="<second@x>")
    res = run(db, reply, classifier, gateway)
    assert res.action == "threaded" and res.ticket.id == t.id
    assert db.query(Ticket).count() == 1
    log = db.scalar(select(EmailLog).where(EmailLog.message_id == "second@x"))
    assert log.kind == "requester_reply" and log.ticket_id == t.id
    assert db.query(EmailLog).filter_by(direction="outbound").count() == 1  # no new auto-reply
    assert t.last_requester_activity_at is not None


def test_threaded_by_in_reply_to(db, classifier, gateway):
    t = run(db, make_eml(msg_id="<first@x>"), classifier, gateway).ticket
    outbox.send_pending(db, gateway)
    out = db.scalar(select(EmailLog).where(EmailLog.direction == "outbound"))
    reply = make_eml(subject="Re: Hello there", msg_id="<r@x>",
                     extra_headers={"In-Reply-To": f"<{out.message_id}>"})
    res = run(db, reply, classifier, gateway)
    assert res.action == "threaded" and res.ticket.id == t.id


def test_unknown_ticket_number_creates_new(db, classifier, gateway):
    res = run(db, make_eml(subject="Re: [TKT-2026-99999] ghost"), classifier, gateway)
    assert res.action == "created"


def test_reply_status_effects(db, classifier, gateway):
    t = run(db, make_eml(msg_id="<first@x>"), classifier, gateway).ticket
    tickets.transition(db, t, "in_progress")
    tickets.transition(db, t, "waiting")
    db.commit()
    run(db, make_eml(subject=f"[{t.number}] x", msg_id="<r1@x>"), classifier, gateway)
    assert t.status == "in_progress"
    tickets.transition(db, t, "resolved")
    db.commit()
    run(db, make_eml(subject=f"[{t.number}] x", msg_id="<r2@x>"), classifier, gateway)
    assert t.status == "open"


def test_reply_to_closed_creates_followup(db, classifier, gateway):
    t = run(db, make_eml(msg_id="<first@x>"), classifier, gateway).ticket
    tickets.transition(db, t, "resolved")
    tickets.transition(db, t, "closed")
    db.commit()
    res = run(db, make_eml(subject=f"Re: [{t.number}] x", body="Again", msg_id="<r@x>"), classifier, gateway)
    assert res.action == "created" and res.ticket.id != t.id
    assert res.ticket.body_text.startswith(f"Follow-up to {t.number}")
    assert t.status == "closed"


def test_auto_reply_loop_guard(db, classifier, gateway):
    for i in range(5):
        run(db, make_eml(msg_id=f"<l{i}@x>", subject=f"s{i}"), classifier, gateway)
    assert db.query(Ticket).count() == 5
    assert db.query(EmailLog).filter_by(direction="outbound", kind="auto_reply").count() == 3


def test_send_failure_retries_then_fails(db, classifier, gateway):
    run(db, make_eml(), classifier, gateway)
    gateway.fail = True
    now = utcnow()
    for _ in range(5):
        outbox.send_pending(db, gateway, now)
        now += timedelta(hours=3)
    row = db.scalar(select(EmailLog).where(EmailLog.direction == "outbound"))
    assert row.status == "failed" and row.attempts == 5 and "boom" in row.error
    assert db.query(Ticket).count() == 1  # ticket unaffected


# ---------------------------------------------------------------- Day 3: threading rule 3, urgent heads-up
def test_threading_rule3_gmail_thread_id(db, classifier, gateway):
    first = run(db, RawInbound(make_eml(msg_id="<r3a@x>"), gmail_id="g1", thread_id="thr-9"), classifier, gateway).ticket
    assert first.gmail_thread_id == "thr-9"
    reply = make_eml(subject="Re: something else", msg_id="<r3b@x>", body="Extra detail from me.")
    res = run(db, RawInbound(reply, gmail_id="g2", thread_id="thr-9"), classifier, gateway)
    assert res.action == "threaded" and res.ticket.id == first.id
    assert db.query(Ticket).count() == 1
    other = run(db, RawInbound(make_eml(msg_id="<r3c@x>"), gmail_id="g3", thread_id="thr-10"), classifier, gateway)
    assert other.action == "created"


def test_keyword_mode_hard_impact_everyone_is_urgent_and_notifies_lead(db, gateway):
    from app.classifier.keyword import KeywordClassifier

    raw = make_eml(
        subject="VPN outage",
        body="The VPN is down and everyone cannot log in to the network. Nobody can work.",
        msg_id="<urgent1@x>",
    )
    res = intake.process_inbound(db, raw, KeywordClassifier(), gateway)
    t = res.ticket
    assert t.priority == "urgent" and t.status == "open"
    assert db.get(Department, t.department_id).code == "IT"
    mails = db.scalars(select(EmailLog).where(EmailLog.ticket_id == t.id, EmailLog.direction == "outbound")).all()
    kinds = sorted(m.kind for m in mails)
    assert kinds == ["auto_reply", "escalation"]
    heads_up = next(m for m in mails if m.kind == "escalation")
    assert heads_up.to_addr == "it.lead@example.com" and heads_up.status == "queued"
    assert t.number in heads_up.subject and f"/tickets/{t.number}" in heads_up.body_text
    outbox.send_pending(db, gateway)
    sent = {m.to: m for m in gateway.sent}
    assert sent["it.lead@example.com"].auto_submitted


def test_non_urgent_ticket_sends_no_heads_up(db, classifier, gateway):
    t = run(db, make_eml(), classifier, gateway).ticket
    assert db.query(EmailLog).filter_by(ticket_id=t.id, kind="escalation").count() == 0