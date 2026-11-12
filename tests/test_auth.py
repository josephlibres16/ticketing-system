import pytest
from sqlalchemy import select

from app import security
from app.models import User
from tests.conftest import login, make_ticket, page_csrf, seed_password


@pytest.fixture
def client(make_client):
    return make_client()


def test_protected_pages_redirect_to_login(client):
    for path in ("/", "/tickets", "/triage", "/tickets/TKT-2026-00001"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login", path


def test_login_page_ok_and_healthz_public(client):
    assert client.get("/login").status_code == 200
    assert client.get("/healthz").status_code == 200


def test_login_success_redirects_and_session_works(client):
    r = login(client, "it.agent1@example.com")
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert client.get("/").status_code == 200


def test_login_wrong_password_and_unknown_user_same_message(client):
    r1 = login(client, "it.agent1@example.com", "wrong-password")
    r2 = login(client, "nobody@example.com", "wrong-password")
    assert r1.status_code == 401 and r2.status_code == 401
    assert "Invalid email or password." in r1.text and "Invalid email or password." in r2.text


def test_inactive_user_cannot_log_in(client, db):
    u = db.scalar(select(User).where(User.email == "it.agent2@example.com"))
    u.is_active = False
    db.commit()
    assert login(client, "it.agent2@example.com").status_code == 401


def test_login_throttle_429_after_five_failures(client):
    for _ in range(5):
        assert login(client, "it.agent1@example.com", "bad").status_code == 401
    # even the right password is refused while locked
    assert login(client, "it.agent1@example.com").status_code == 429
    # other accounts are unaffected
    assert login(client, "hr.agent1@example.com").status_code == 303


def test_successful_login_clears_failures(client):
    for _ in range(4):
        login(client, "it.agent1@example.com", "bad")
    assert login(client, "it.agent1@example.com").status_code == 303
    assert not security.login_locked("it.agent1@example.com")


def test_throttle_window_expires():
    security.record_login_failure("x@example.com", now=0.0)
    for _ in range(4):
        security.record_login_failure("x@example.com", now=1.0)
    assert security.login_locked("x@example.com", now=2.0)
    assert not security.login_locked("x@example.com", now=security.LOGIN_WINDOW_SECONDS + 5)


def test_login_requires_csrf(client):
    client.get("/login")
    r = client.post("/login", data={"email": "it.agent1@example.com", "password": seed_password()})
    assert r.status_code == 403
    r = client.post(
        "/login",
        data={"email": "it.agent1@example.com", "password": seed_password(), "csrf_token": "bogus"},
    )
    assert r.status_code == 403


def test_session_is_reissued_on_login(client):
    before = page_csrf(client, "/login")
    login(client, "it.agent1@example.com")
    after = page_csrf(client, "/")
    assert before != after


def test_logout_clears_session(client):
    login(client, "it.agent1@example.com")
    token = page_csrf(client, "/")
    r = client.post("/logout", data={"csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303
    assert client.get("/", follow_redirects=False).status_code == 303


def test_logout_requires_csrf(client):
    login(client, "it.agent1@example.com")
    assert client.post("/logout").status_code == 403
    assert client.get("/", follow_redirects=False).status_code == 200


def test_cross_department_ticket_is_404(client, db):
    hr = make_ticket(db, "HR")
    it = make_ticket(db, "IT")
    login(client, "it.agent1@example.com")
    assert client.get(f"/tickets/{it.number}").status_code == 200
    assert client.get(f"/tickets/{hr.number}").status_code == 404
    # nonexistent looks identical
    assert client.get("/tickets/TKT-2026-99999").status_code == 404


def test_cross_department_post_is_404(client, db):
    hr = make_ticket(db, "HR")
    login(client, "it.agent1@example.com")
    token = page_csrf(client, "/")
    r = client.post(f"/tickets/{hr.number}/notes", data={"body": "hi", "csrf_token": token})
    assert r.status_code == 404


def test_agent_list_scoped_to_department(client, db):
    hr = make_ticket(db, "HR", subject="Need help hr")
    it = make_ticket(db, "IT", subject="Need help it")
    login(client, "it.agent1@example.com")
    html = client.get("/tickets").text
    assert it.number in html and hr.number not in html


def test_role_guards(client, db):
    login(client, "it.agent1@example.com")
    assert client.get("/triage").status_code == 403
    token = page_csrf(client, "/")
    t = make_ticket(db, "IT")
    r = client.post(f"/tickets/{t.number}/department", data={"department_id": 2, "csrf_token": token})
    assert r.status_code == 403


def test_lead_sees_triage_admin_sees_all(client, make_client, db):
    triage = make_ticket(db, "UNCLEAR", confidence=0.3)
    assert triage.status == "triage" and triage.department_id is None
    hr = make_ticket(db, "HR")
    login(client, "it.lead@example.com")
    assert client.get(f"/tickets/{triage.number}").status_code == 200
    assert client.get(f"/tickets/{hr.number}").status_code == 404
    admin = make_client()
    login(admin, "admin@example.com")
    assert admin.get(f"/tickets/{hr.number}").status_code == 200


def test_ticket_scope_filter(db):
    from app.models import Ticket

    it = make_ticket(db, "IT")
    hr = make_ticket(db, "HR")
    tri = make_ticket(db, "UNCLEAR", confidence=0.1)
    agent = db.scalar(select(User).where(User.email == "it.agent1@example.com"))
    lead = db.scalar(select(User).where(User.email == "it.lead@example.com"))
    admin = db.scalar(select(User).where(User.role == "admin"))

    def ids(u):
        return set(db.scalars(select(Ticket.id).where(security.ticket_scope(u))).all())

    assert ids(agent) == {it.id}
    assert ids(lead) == {it.id, tri.id}
    assert ids(admin) == {it.id, hr.id, tri.id}


def test_security_headers(client):
    r = client.get("/login")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["referrer-policy"] == "same-origin"
