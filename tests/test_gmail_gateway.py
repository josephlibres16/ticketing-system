import pytest
from sqlalchemy import select

from app.config import Settings
from app.mail import factory
from app.mail.base import OutboundEmail
from app.mail.console import ConsoleGateway
from app.mail.gmail import POLL_QUERY, PROCESSED_LABEL, GmailConfigError, GmailGateway
from app.models import EmailLog
from app.scheduler import run_tick
from tests.conftest import make_eml
from tests.fake_gmail import FakeGmailService
from tests.fakes import FakeClassifier, make_classification


@pytest.fixture
def svc():
    return FakeGmailService()


@pytest.fixture
def gmail(svc):
    return GmailGateway(Settings(SUPPORT_EMAIL="helpdesk@example.com"), service=svc)


def test_query_uses_label_not_unread():
    assert PROCESSED_LABEL == "ticketing-processed"
    assert POLL_QUERY == "in:inbox -label:ticketing-processed -label:ticketing-failed newer_than:3d"


def test_fetch_new_oldest_first_with_ids(svc, gmail):
    g1 = svc.add_inbound(make_eml(msg_id="<a@x>"), thread_id="t1")
    g2 = svc.add_inbound(make_eml(msg_id="<b@x>"), thread_id="t2")
    got = gmail.fetch_new()
    assert [r.gmail_id for r in got] == [g1, g2]
    assert [r.thread_id for r in got] == ["t1", "t2"]
    assert b"Message-ID: <a@x>" in got[0].raw
    assert svc.list_calls[0]["q"] == POLL_QUERY and svc.list_calls[0]["maxResults"] == 25


def test_fetch_new_skips_unreadable_message(svc, gmail):
    bad = svc.add_inbound(make_eml(msg_id="<a@x>"))
    good = svc.add_inbound(make_eml(msg_id="<b@x>"))
    svc.fail_get.add(bad)
    assert [r.gmail_id for r in gmail.fetch_new()] == [good]


def test_mark_processed_creates_label_once_and_hides_message(svc, gmail):
    g1 = svc.add_inbound(make_eml(msg_id="<a@x>"))
    g2 = svc.add_inbound(make_eml(msg_id="<b@x>"))
    gmail.mark_processed(g1)
    gmail.mark_processed(g2)
    assert svc.created_labels == [PROCESSED_LABEL]
    label_id = svc.label_store[PROCESSED_LABEL]
    assert svc.modified[0][1] == {"addLabelIds": [label_id], "removeLabelIds": ["UNREAD"]}
    assert gmail.fetch_new() == []  # both labelled now


def test_mark_processed_reuses_existing_label(svc, gmail):
    svc.label_store[PROCESSED_LABEL] = "Label_9"
    g = svc.add_inbound(make_eml())
    gmail.mark_processed(g)
    assert svc.created_labels == []
    assert svc.modified[0][1]["addLabelIds"] == ["Label_9"]


def test_send_threading_headers_and_readback(svc, gmail):
    res = gmail.send(
        OutboundEmail(
            to="alice@example.com", subject="[TKT-2026-00001] Printer", body="Hello",
            from_addr="helpdesk@example.com", in_reply_to="orig@example.com",
            references=["orig@example.com"], thread_id="thr-77", auto_submitted=True,
        )
    )
    assert svc.sent_bodies[0]["threadId"] == "thr-77"
    m = svc.sent_messages()[0]
    assert m["To"] == "alice@example.com" and m["From"] == "helpdesk@example.com"
    assert m["Subject"] == "[TKT-2026-00001] Printer"
    assert m["In-Reply-To"] == "<orig@example.com>"
    assert m["References"] == "<orig@example.com>"
    assert m["Auto-Submitted"] == "auto-replied"
    assert res.thread_id == "thr-77"
    assert res.gmail_id and res.message_id == f"gmail-{res.gmail_id}@mail.gmail.com"


def test_send_plain_agent_reply_has_no_auto_submitted_or_thread(svc, gmail):
    res = gmail.send(OutboundEmail(to="a@example.com", subject="s", body="b", auto_submitted=False))
    assert "threadId" not in svc.sent_bodies[0]
    m = svc.sent_messages()[0]
    assert m["Auto-Submitted"] is None and m["In-Reply-To"] is None
    assert m["From"] == "helpdesk@example.com"  # falls back to SUPPORT_EMAIL
    assert res.thread_id and res.thread_id.startswith("newthr-")  # taken from Gmail's response


def test_send_survives_failed_readback(svc, gmail):
    svc.fail_readback = True
    res = gmail.send(OutboundEmail(to="a@example.com", subject="s", body="b"))
    assert res.gmail_id and res.message_id is None


def test_rejects_header_injection(svc, gmail):
    with pytest.raises(ValueError):
        gmail.send(OutboundEmail(to="a@example.com", subject="x\r\nBcc: evil@example.com", body="b"))
    assert svc.sent_bodies == []


def test_missing_credentials_fail_lazily():
    g = GmailGateway(Settings(GMAIL_CLIENT_ID="", GMAIL_CLIENT_SECRET="", GMAIL_REFRESH_TOKEN=""))
    with pytest.raises(GmailConfigError):
        g.fetch_new()


def test_factory_backends(monkeypatch):
    factory.reset_gateway_cache()
    assert isinstance(factory.get_gateway(Settings(MAIL_BACKEND="console")), ConsoleGateway)
    gm = factory.get_gateway(Settings(MAIL_BACKEND="Gmail"))
    assert isinstance(gm, GmailGateway) and factory.get_gateway(Settings(MAIL_BACKEND="gmail")) is gm
    with pytest.raises(ValueError):
        factory.get_gateway(Settings(MAIL_BACKEND="smtp"))
    factory.reset_gateway_cache()


def test_poll_end_to_end_with_gmail_gateway(engine, db, svc, gmail):
    """Gmail inbox -> ticket (threadId stored) -> auto-reply sent in the same thread -> no dupes on re-poll."""
    from sqlalchemy.orm import sessionmaker

    sf = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    svc.add_inbound(make_eml(subject="Printer broken", msg_id="<p1@x>"), thread_id="thr-A")
    fc = FakeClassifier(make_classification("IT", 0.95))

    r1 = run_tick("poll", session_factory=sf, gateway=gmail, classifier=fc)
    assert r1["created"] == 1 and r1["sent"] == 1
    assert svc.created_labels == [PROCESSED_LABEL]

    from app.models import Ticket

    with sf() as s:
        t = s.scalar(select(Ticket))
        assert t.gmail_thread_id == "thr-A"
        out = s.scalar(select(EmailLog).where(EmailLog.direction == "outbound"))
        assert out.status == "sent" and out.message_id and out.gmail_thread_id == "thr-A"
    assert svc.sent_bodies[0]["threadId"] == "thr-A"

    # the requester replies inside the thread (no ticket tag, no In-Reply-To): rule 3 threads it
    svc.add_inbound(make_eml(subject="more info", msg_id="<p2@x>", body="It is the 3rd floor printer."), thread_id="thr-A")
    r2 = run_tick("poll", session_factory=sf, gateway=gmail, classifier=fc)
    assert r2["threaded"] == 1 and r2["sent"] == 0
    r3 = run_tick("poll", session_factory=sf, gateway=gmail, classifier=fc)
    assert r3.get("created", 0) == 0 and r3["sent"] == 0
    with sf() as s:
        assert s.query(Ticket).count() == 1
