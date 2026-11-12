import pytest
from sqlalchemy import select

from app.models import Ticket
from tests.conftest import login, make_eml, page_csrf
from tests.fakes import FakeClassifier, make_classification


@pytest.fixture(autouse=True)
def fake_classifier(monkeypatch):
    monkeypatch.setattr(
        "app.routers.admin.get_classifier", lambda settings: FakeClassifier(make_classification("IT", 0.95))
    )


@pytest.fixture
def admin(make_client):
    c = make_client()
    login(c, "admin@example.com")
    return c


def post(client, **kw):
    files = kw.pop("files", None)
    data = {"csrf_token": page_csrf(client, "/admin/ingest"), **kw}
    return client.post("/admin/ingest", data=data, files=files or {"eml": ("", b"")}, follow_redirects=False)


def test_form_is_admin_only(make_client, admin):
    assert admin.get("/admin/ingest").status_code == 200
    agent = make_client()
    login(agent, "it.agent1@example.com")
    assert agent.get("/admin/ingest").status_code == 403
    assert make_client().get("/admin/ingest", follow_redirects=False).status_code == 303


def test_nav_link_only_for_admins(make_client, admin):
    assert 'href="/admin/ingest"' in admin.get("/").text
    agent = make_client()
    login(agent, "it.agent1@example.com")
    assert 'href="/admin/ingest"' not in agent.get("/").text


def test_post_requires_csrf(admin):
    r = admin.post("/admin/ingest", data={"from_addr": "a@b.com", "body": "help"}, files={"eml": ("", b"")})
    assert r.status_code == 403


def test_paste_creates_ticket_and_sends_auto_reply(admin, db, gateway):
    r = post(admin, from_addr="Jane Doe <jane@example.com>", subject="VPN is down", body="Cannot connect to VPN.")
    assert r.status_code == 303
    t = db.scalar(select(Ticket))
    assert r.headers["location"] == f"/tickets/{t.number}"
    assert t.requester_email == "jane@example.com" and t.subject == "VPN is down"
    assert len(gateway.sent) == 1 and gateway.sent[0].to == "jane@example.com"
    assert t.number in gateway.sent[0].subject
    page = admin.get(r.headers["location"]).text
    assert "Ingest result: created" in page


def test_paste_twice_makes_two_tickets(admin, db):
    post(admin, from_addr="jane@example.com", subject="A", body="first")
    post(admin, from_addr="jane@example.com", subject="A", body="first")
    assert db.query(Ticket).count() == 2  # each paste gets a fresh Message-ID


def test_eml_upload_runs_pipeline_and_dedupes(admin, db):
    raw = make_eml(subject="Printer", msg_id="<up1@x>")
    r1 = post(admin, files={"eml": ("p.eml", raw, "message/rfc822")})
    assert r1.status_code == 303 and r1.headers["location"].startswith("/tickets/")
    r2 = post(admin, files={"eml": ("p.eml", raw, "message/rfc822")})
    assert db.query(Ticket).count() == 1
    assert "duplicate" in admin.get(r2.headers["location"]).text


def test_ignored_mail_redirects_back_with_reason(admin, db):
    raw = make_eml(extra_headers={"Auto-Submitted": "auto-replied"}, msg_id="<ooo@x>")
    r = post(admin, files={"eml": ("ooo.eml", raw, "message/rfc822")})
    assert r.status_code == 303 and r.headers["location"] == "/admin/ingest"
    assert "ignored" in admin.get("/admin/ingest").text
    assert db.query(Ticket).count() == 0


@pytest.mark.parametrize(
    "kw",
    [
        {"from_addr": "", "subject": "s", "body": "text"},
        {"from_addr": "not-an-address", "subject": "s", "body": "text"},
        {"from_addr": "a@b.com", "subject": "s", "body": "   "},
        {"from_addr": "a@b.com", "subject": "x\r\nBcc: evil@example.com", "body": "text"},
    ],
)
def test_invalid_paste_is_400_and_creates_nothing(admin, db, kw):
    r = post(admin, **kw)
    assert r.status_code == 400 and "alert" in r.text
    assert db.query(Ticket).count() == 0
