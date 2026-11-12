"""Regression tests for the Day 4 architect final review (SPEC section 10)."""
import threading
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.mail.base import SendResult
from app.mail.parser import parse_eml
from app.models import Department, EmailLog, Ticket, TicketStatusHistory, User
from app.services import escalation, intake, outbox, tickets
from tests.conftest import make_eml, make_ticket
from tests.fakes import FakeClassifier, make_classification


def run(db, raw, classifier=None):
    return intake.process_inbound(db, raw, classifier or FakeClassifier())


def esc_emails(db, ticket):
    return db.scalars(
        select(EmailLog).where(
            EmailLog.ticket_id == ticket.id, EmailLog.kind == "escalation", EmailLog.direction == "outbound"
        ).order_by(EmailLog.id)
    ).all()


def notes(db, ticket):
    return [
        h.note for h in db.scalars(
            select(TicketStatusHistory).where(
                TicketStatusHistory.ticket_id == ticket.id, TicketStatusHistory.event_type == "note"
            )
        )
    ]


# ---------------------------------------------------------------- open issue 1: urgent in triage
def test_urgent_triage_ticket_alerts_admins_at_creation(db):
    t = make_ticket(db, "IT", confidence=0.3, priority="urgent")
    assert t.status == "triage" and t.priority == "urgent"
    mails = esc_emails(db, t)
    assert [m.to_addr for m in mails] == ["admin@example.com"]
    assert "triage" in mails[0].body_text.lower()


def test_high_triage_and_non_request_urgent_send_no_heads_up(db):
    high = make_ticket(db, "IT", confidence=0.3, priority="high")
    assert high.status == "triage" and esc_emails(db, high) == []
    spam = run(
        db, make_eml(msg_id="<spam@x>"),
        FakeClassifier(make_classification("UNCLEAR", 0.9, priority="urgent", pconf=0.9, is_request=False)),
    ).ticket
    assert spam.status == "triage" and esc_emails(db, spam) == []


def test_e4_uses_one_hour_for_urgent_triage(db):
    t = make_ticket(db, "IT", confidence=0.3, priority="urgent")
    before = len(esc_emails(db, t))
    assert escalation.run_escalations(db, t.created_at + timedelta(minutes=59))["E4"] == 0
    now = t.created_at + timedelta(hours=1, minutes=1)
    assert escalation.run_escalations(db, now)["E4"] == 1
    assert len(esc_emails(db, t)) == before + 1
    assert "after 1 hour" in esc_emails(db, t)[-1].body_text
    assert escalation.run_escalations(db, now)["E4"] == 0


def test_routing_urgent_ticket_out_of_triage_alerts_new_lead(db):
    t = make_ticket(db, "IT", confidence=0.3, priority="urgent")
    admin = db.scalar(select(User).where(User.role == "admin"))
    hr = db.scalar(select(Department).where(Department.code == "HR"))
    tickets.change_department(db, t, hr, admin)
    db.commit()
    assert "hr.lead@example.com" in [m.to_addr for m in esc_emails(db, t)]


# ---------------------------------------------------------------- open issue 2 + hijack rule
def test_staff_reply_to_escalation_becomes_internal_note(db):
    t = make_ticket(db, "IT", priority="urgent")  # heads-up to it.lead
    tickets.transition(db, t, "resolved")
    db.commit()
    reply = make_eml(
        subject=f"Re: [{t.number}] Need help please", body="I will look at this myself.",
        frm="IT Lead <it.lead@example.com>", msg_id="<lead-reply@x>",
    )
    res = run(db, reply)
    assert res.action == "threaded" and res.ticket.id == t.id
    db.refresh(t)
    assert t.status == "resolved"  # not reopened
    log = db.scalar(select(EmailLog).where(EmailLog.message_id == "lead-reply@x"))
    assert log.direction == "inbound" and log.kind == "escalation" and log.ticket_id == t.id
    assert any(n.startswith("Internal note: I will look at this myself.") for n in notes(db, t))
    # replies to the requester still thread on the requester's own message
    assert tickets.latest_inbound_message_id(db, t) != "lead-reply@x"
    assert db.query(Ticket).count() == 1


def test_outsider_with_ticket_tag_is_appended_without_status_effect(db):
    t = make_ticket(db, "IT")
    tickets.transition(db, t, "resolved")
    db.commit()
    seen = t.last_requester_activity_at
    res = run(db, make_eml(subject=f"[{t.number}] hi", frm="Mallory <mallory@evil.test>", msg_id="<mal@x>"))
    assert res.action == "threaded"
    db.refresh(t)
    assert t.status == "resolved" and t.last_requester_activity_at == seen
    log = db.scalar(select(EmailLog).where(EmailLog.message_id == "mal@x"))
    assert log.kind == "requester_reply" and log.from_addr == "mallory@evil.test"
    assert any("mallory@evil.test" in n and "not the requester" in n for n in notes(db, t))
    assert db.query(EmailLog).filter_by(direction="outbound", to_addr="mallory@evil.test").count() == 0


# ---------------------------------------------------------------- intake robustness
def test_missing_or_malformed_sender_is_ignored(db):
    for i, frm in enumerate(["", "no-at-sign", '"a@x.com, b@y.com" <>']):
        raw = make_eml(msg_id=f"<bad{i}@x>", frm=frm) if frm else make_eml(msg_id=f"<bad{i}@x>").replace(
            b"From: Alice <alice@example.com>\n", b""
        )
        res = run(db, raw)
        assert res.action == "ignored", frm
    assert db.query(Ticket).count() == 0
    assert db.query(EmailLog).filter_by(direction="outbound").count() == 0


def test_parser_strips_nul_and_bounds_ids():
    long_id = "<" + "a" * 400 + "@x>"
    raw = make_eml(subject="Printer", body="It is bro\x00ken", msg_id=long_id,
                   extra_headers={"In-Reply-To": "<" + "b" * 400 + "@x>"})
    p = parse_eml(raw)
    assert "\x00" not in p.body_text and "\x00" not in p.subject
    assert len(p.message_id) <= 255 and p.message_id.endswith("@long")
    assert p.in_reply_to is None
    assert parse_eml(raw).message_id == p.message_id  # stable -> still deduplicates


def test_intake_rolls_back_on_unexpected_error(db):
    class Boom:
        def classify(self, email):
            raise RuntimeError("classifier exploded")

    try:
        intake.process_inbound(db, make_eml(msg_id="<boom@x>"), Boom())
    except RuntimeError:
        pass
    assert not db.new and not db.dirty
    assert db.query(EmailLog).count() == 0 and db.query(Ticket).count() == 0


# ---------------------------------------------------------------- outbox
def test_concurrent_send_pending_sends_each_email_once(engine, db):
    make_ticket(db, "IT")  # queues one auto-reply
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    sent = []
    first_in_send = threading.Event()
    release = threading.Event()

    class SlowGateway:
        logs_only = False

        def send(self, msg):
            sent.append(msg)
            first_in_send.set()
            release.wait(5)
            return SendResult(message_id=f"<slow-{len(sent)}@test>", gmail_id=None, thread_id=None)

    gw = SlowGateway()

    def worker():
        with Session() as s:
            outbox.send_pending(s, gw)

    a = threading.Thread(target=worker)
    b = threading.Thread(target=worker)
    a.start()
    assert first_in_send.wait(5)
    b.start()
    release.set()
    a.join(10)
    b.join(10)
    assert len(sent) == 1


def test_send_pending_survives_commit_failure(db, gateway, monkeypatch):
    make_ticket(db, "IT")

    def bad_commit():
        raise RuntimeError("connection dropped")

    monkeypatch.setattr(db, "commit", bad_commit)
    outbox.send_pending(db, gateway)  # must not raise
