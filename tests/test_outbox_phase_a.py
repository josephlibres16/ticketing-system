"""Outbox exactly-once, backoff, channel errors, breaker, recovery (SPEC 11.1, 11.4)."""
import re
from datetime import timedelta

import pytest
from google.auth.exceptions import RefreshError
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.db import utcnow
from app.mail.base import SendResult
from app.models import AdminAlert, EmailLog, Ticket, TicketStatusHistory
from app.services import outbox, tickets
from tests.conftest import login, make_ticket, page_csrf


def out_rows(db, kind=None):
    q = select(EmailLog).where(EmailLog.direction == "outbound").order_by(EmailLog.id)
    if kind:
        q = q.where(EmailLog.kind == kind)
    db.expire_all()
    return db.scalars(q).all()


def _queue(db, ticket, key, kind="status_update"):
    return outbox.queue_email(
        db, ticket, kind, "req@example.com", "status_update",
        {"requester_name": "R", "update": "u", "status_label": "Open"}, dedupe_key=key,
    )


# ------------------------------------------------------------------ queue side
def test_dedupe_key_required():
    with pytest.raises(TypeError):
        outbox.queue_email(None, None, "alert", "a@b.c", "alert", {})  # type: ignore[call-arg]


def test_duplicate_key_is_noop_and_caller_change_still_commits(db):
    t = make_ticket(db, "IT")
    n = len(out_rows(db))
    assert _queue(db, t, "k:1") is not None
    assert _queue(db, t, "k:1") is None
    t.summary = "changed after dedupe"
    db.commit()
    db.expire_all()
    assert len(out_rows(db)) == n + 1
    assert db.get(Ticket, t.id).summary == "changed after dedupe"


def test_keys_follow_spec_formats(db):
    t = make_ticket(db, "IT")
    keys = {r.kind: r.dedupe_key for r in out_rows(db)}
    assert keys["auto_reply"] == f"auto:{t.id}"
    tickets.transition(db, t, "in_progress", actor_label="agent")
    db.commit()
    h = db.scalar(
        select(TicketStatusHistory.id).where(TicketStatusHistory.ticket_id == t.id, TicketStatusHistory.event_type == "status_change")
    )
    assert out_rows(db, "status_update")[0].dedupe_key == f"status:{t.id}:{h}"


def test_alert_without_ticket_queues(db):
    row = outbox.queue_email(
        db, None, "alert", "admin@example.com", "alert",
        {"recipient_name": "A", "alert_message": "m", "count": 1, "link": "x"},
        subject="[Helpdesk alert] m", dedupe_key="alert:x:1:u1",
    )
    assert row.ticket_id is None and row.subject == "[Helpdesk alert] m" and "m" in row.body_text


# ------------------------------------------------------------------ reply form
@pytest.fixture
def agent(make_client):
    c = make_client()
    login(c, "it.agent1@example.com")
    return c


def _reply(client, number, nonce, body="hello there"):
    token = page_csrf(client, "/")
    return client.post(
        f"/tickets/{number}/reply",
        data={"csrf_token": token, "body": body, "idem": nonce},
        follow_redirects=False,
    )


def test_reply_form_has_nonce(agent, db):
    t = make_ticket(db, "IT")
    html = agent.get(f"/tickets/{t.number}").text
    assert re.search(r'name="idem" value="[0-9a-f]{32}"', html)


def test_double_reply_submit_sends_once_with_one_timeline_note(agent, db, gateway):
    t = make_ticket(db, "IT")
    nonce = "a" * 32
    assert _reply(agent, t.number, nonce).status_code == 303
    r2 = _reply(agent, t.number, nonce)
    assert r2.status_code == 303
    assert "Reply already sent." in agent.get(f"/tickets/{t.number}").text
    assert len(out_rows(db, "agent_reply")) == 1
    sent_replies = [m for m in gateway.sent if m.subject.startswith("Re:")]
    assert len(sent_replies) == 1
    db.expire_all()
    notes = [h for h in db.scalars(select(TicketStatusHistory).where(TicketStatusHistory.ticket_id == t.id))
             if (h.note or "").startswith("Public reply sent")]
    assert len(notes) == 1


def test_reply_integrity_error_gives_flash(agent, db, monkeypatch):
    """A true race loses on the unique constraint at commit: roll back, flash, no 500."""
    from sqlalchemy.exc import IntegrityError

    from app.services import tickets as svc

    t = make_ticket(db, "IT")

    def boom(*a, **k):
        raise IntegrityError("stmt", {}, Exception("dup"))

    monkeypatch.setattr(svc, "post_reply", boom)
    r = _reply(agent, t.number, "b" * 32)
    assert r.status_code == 303
    assert "Reply already sent." in agent.get(f"/tickets/{t.number}").text


def test_reply_without_nonce_still_works_and_keyed_by_history(agent, db):
    t = make_ticket(db, "IT")
    assert _reply(agent, t.number, "").status_code == 303
    assert re.fullmatch(rf"reply:{t.id}:h\d+", out_rows(db, "agent_reply")[0].dedupe_key)


# ------------------------------------------------------------------ send side
def _one_queued(db):
    make_ticket(db, "IT")  # queues exactly one auto_reply
    rows = out_rows(db, "auto_reply")
    assert len(rows) == 1
    return rows[0]


def test_claim_is_persisted_before_send_with_own_message_id(db, engine, gateway):
    row = _one_queued(db)
    other = sessionmaker(bind=engine)()
    seen = {}
    real_send = gateway.send

    def spy(msg):
        r = other.get(EmailLog, row.id)
        other.refresh(r)
        seen.update(status=r.status, attempts=r.attempts, mid=r.message_id, hdr=msg.message_id)
        return real_send(msg)

    gateway.send = spy
    assert outbox.send_pending(db, gateway) == 1
    other.close()
    assert seen["status"] == "sending" and seen["attempts"] == 1
    assert seen["mid"] and seen["hdr"] == seen["mid"]
    assert re.fullmatch(r"tkt-\d{4}-\d{5}\.\d+\.[0-9a-f]{8}@example\.com", seen["mid"])
    assert out_rows(db)[0].status == "sent"


def test_backoff_schedule_and_not_retried_early(db, gateway):
    row = _one_queued(db)
    gateway.fail = True
    now = utcnow()
    schedule = [timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2)]
    for n, delay in enumerate(schedule, start=1):
        outbox.send_pending(db, gateway, now)
        r = out_rows(db)[0]
        assert r.status == "queued" and r.attempts == n and r.next_attempt_at == now + delay
        before = gateway.send_attempts
        outbox.send_pending(db, gateway, now + delay - timedelta(seconds=1))  # not due yet
        assert gateway.send_attempts == before
        now = now + delay
    assert row.id == out_rows(db)[0].id


def test_fifth_failure_marks_failed_and_raises_one_alert_without_email(db, gateway):
    _one_queued(db)
    gateway.fail = True
    now = utcnow()
    for _ in range(5):
        outbox.send_pending(db, gateway, now)
        now += timedelta(hours=3)
    r = out_rows(db, "auto_reply")[0]
    assert r.status == "failed" and r.attempts == 5
    alerts = db.scalars(select(AdminAlert)).all()
    assert [(a.key, a.status) for a in alerts] == [("outbound_failed", "open")]
    assert not out_rows(db, "alert")


def test_refresh_error_consumes_no_attempt_and_stops_run(db, gateway):
    make_ticket(db, "IT")
    make_ticket(db, "HR")
    gateway.fail_exc = RefreshError("invalid_grant")
    now = utcnow()
    assert outbox.send_pending(db, gateway, now) == 0
    assert gateway.send_attempts == 1  # run stopped after the first channel error
    rows = out_rows(db, "auto_reply")
    assert all(r.status == "queued" and r.attempts == 0 for r in rows)
    assert rows[0].next_attempt_at == now + timedelta(minutes=5)
    assert db.scalar(select(AdminAlert).where(AdminAlert.key == "gmail_auth")).status == "open"
    assert not out_rows(db, "alert")  # mail-channel alerts are never emailed
    # token re-issued: mail flows by itself once due
    gateway.fail_exc = None
    assert outbox.send_pending(db, gateway, now + timedelta(minutes=6)) == 2


def test_gmail_outage_for_ten_ticks_one_alert_zero_emails(db, gateway):
    make_ticket(db, "IT")
    gateway.fail_exc = RefreshError("invalid_grant")
    now = utcnow()
    for i in range(10):
        outbox.send_pending(db, gateway, now + timedelta(minutes=6 * i))
    assert out_rows(db, "auto_reply")[0].status == "queued"
    assert out_rows(db, "auto_reply")[0].attempts == 0
    alerts = db.scalars(select(AdminAlert)).all()
    assert len(alerts) == 1 and alerts[0].count == 10
    assert not out_rows(db, "alert")


def test_breaker_stops_run_after_two_consecutive_failures(db, gateway):
    for d in ("IT", "HR", "FIN", "IT"):
        make_ticket(db, d)
    gateway.fail = True
    outbox.send_pending(db, gateway, utcnow())
    assert gateway.send_attempts == 2
    attempts = sorted(r.attempts for r in out_rows(db, "auto_reply"))
    assert attempts == [0, 0, 1, 1]


def test_stale_sending_recovered_found_marks_sent_not_found_requeues(db, gateway):
    make_ticket(db, "IT")
    make_ticket(db, "HR")
    a, b = out_rows(db, "auto_reply")
    now = utcnow()
    for r, mid in ((a, "found-1@example.com"), (b, "lost-1@example.com")):
        r.status, r.attempts, r.message_id = "sending", 1, mid
        r.last_attempt_at = now - timedelta(minutes=11)
    db.commit()
    gateway.found_sent["found-1@example.com"] = SendResult(message_id="found-1@example.com", gmail_id="G9", thread_id="T9")

    # a `sending` row younger than 10 minutes is left alone
    fresh = out_rows(db, "auto_reply")[1]
    fresh.last_attempt_at = now - timedelta(minutes=2)
    db.commit()
    outbox.send_pending(db, gateway, now)
    rows = out_rows(db, "auto_reply")
    assert rows[0].status == "sent" and rows[0].gmail_id == "G9"
    assert rows[1].status == "sending"
    assert gateway.send_attempts == 0

    rows[1].last_attempt_at = now - timedelta(minutes=11)
    db.commit()
    outbox.send_pending(db, gateway, now + timedelta(minutes=1))
    rows = out_rows(db, "auto_reply")
    assert rows[1].status == "sent" and rows[1].attempts == 2  # requeued, attempt counted, then sent
    assert gateway.send_attempts == 1


def test_send_that_raised_but_was_delivered_is_not_resent(db, gateway):
    """Regression: a timeout after Gmail accepted the mail was retried blindly -> duplicate."""
    _one_queued(db)
    now = utcnow()
    real_send = gateway.send

    def deliver_then_timeout(msg):
        real_send(msg)
        gateway.found_sent[msg.message_id] = SendResult(message_id=msg.message_id, gmail_id="G7", thread_id="T7")
        raise TimeoutError("read timed out")

    gateway.send = deliver_then_timeout
    outbox.send_pending(db, gateway, now)
    r = out_rows(db)[0]
    assert r.status == "queued" and r.attempts == 1
    gateway.send = real_send
    outbox.send_pending(db, gateway, now + timedelta(minutes=1))
    r = out_rows(db)[0]
    assert r.status == "sent" and r.gmail_id == "G7" and r.attempts == 2
    assert len(gateway.sent) == 1  # one real delivery, the retry only looked it up
    assert gateway.find_calls == [r.message_id]


def test_first_attempt_does_not_call_find_sent(db, gateway):
    _one_queued(db)
    assert outbox.send_pending(db, gateway) == 1
    assert gateway.find_calls == []


def test_crash_between_send_and_commit_does_not_duplicate(db, gateway):
    """The gateway accepted the mail but our commit never happened: recovery finds it, no resend."""
    row = _one_queued(db)
    now = utcnow()
    real_send = gateway.send

    class Crash(BaseException):
        pass

    def send_then_crash(msg):
        real_send(msg)
        gateway.found_sent[msg.message_id] = SendResult(message_id=msg.message_id, gmail_id="G1", thread_id=None)
        raise Crash()

    gateway.send = send_then_crash
    with pytest.raises(Crash):
        outbox.send_pending(db, gateway, now)
    db.rollback()
    r = out_rows(db)[0]
    assert r.status == "sending" and r.attempts == 1  # the claim survived
    gateway.send = real_send
    outbox.send_pending(db, gateway, now + timedelta(minutes=11))
    r = out_rows(db)[0]
    assert r.status == "sent" and r.gmail_id == "G1" and row.id == r.id
    assert len(gateway.sent) == 1  # exactly one real send
