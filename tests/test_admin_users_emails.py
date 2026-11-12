import pytest
from sqlalchemy import select

from app.models import Department, EmailLog, User
from tests.conftest import login, make_ticket, page_csrf


@pytest.fixture
def admin(make_client):
    c = make_client()
    login(c, "admin@example.com")
    return c


def dept_id(db, code):
    return db.scalar(select(Department.id).where(Department.code == code))


def create(client, **kw):
    data = {"name": "New Person", "email": "new.person@example.com", "role": "agent",
            "department_id": "", "password": "a-long-temp-password", **kw}
    data.setdefault("csrf_token", page_csrf(client, "/admin/users"))
    return client.post("/admin/users", data=data, follow_redirects=False)


# ------------------------------------------------------------------ access
@pytest.mark.parametrize("path", ["/admin/users", "/admin/emails"])
def test_admin_only(make_client, admin, path):
    assert admin.get(path).status_code == 200
    agent = make_client()
    login(agent, "it.agent1@example.com")
    assert agent.get(path).status_code == 403
    lead = make_client()
    login(lead, "it.lead@example.com")
    assert lead.get(path).status_code == 403
    assert make_client().get(path, follow_redirects=False).status_code == 303


def test_nav_links_admin_only(make_client, admin):
    html = admin.get("/").text
    assert 'href="/admin/users"' in html and 'href="/admin/emails"' in html
    agent = make_client()
    login(agent, "it.agent1@example.com")
    html = agent.get("/").text
    assert 'href="/admin/users"' not in html and 'href="/admin/emails"' not in html


def test_non_admin_cannot_post(make_client, db):
    agent = make_client()
    login(agent, "it.agent1@example.com")
    token = page_csrf(agent, "/")
    r = agent.post("/admin/users", data={"csrf_token": token, "name": "x", "email": "x@y.com", "role": "admin",
                                         "password": "a-long-temp-password"}, follow_redirects=False)
    assert r.status_code == 403
    uid = db.scalar(select(User.id).where(User.email == "it.agent2@example.com"))
    assert agent.post(f"/admin/users/{uid}/toggle", data={"csrf_token": token}).status_code == 403


def test_csrf_required(admin, db):
    r = admin.post("/admin/users", data={"name": "x", "email": "x@y.com", "role": "admin",
                                         "password": "a-long-temp-password"})
    assert r.status_code == 403
    uid = db.scalar(select(User.id).where(User.email == "it.agent2@example.com"))
    assert admin.post(f"/admin/users/{uid}/toggle").status_code == 403
    assert db.get(User, uid).is_active


# ------------------------------------------------------------------ create
def test_create_agent_and_login_as_them(admin, make_client, db):
    r = create(admin, department_id=str(dept_id(db, "HR")), email="  New.Person@Example.com ")
    assert r.status_code == 303
    u = db.scalar(select(User).where(User.email == "new.person@example.com"))
    assert u.role == "agent" and u.department_id == dept_id(db, "HR") and u.is_active
    assert u.password_hash != "a-long-temp-password"
    c = make_client()
    assert login(c, "new.person@example.com", "a-long-temp-password").status_code == 303
    assert c.get("/").status_code == 200


def test_create_admin_has_no_department(admin, db):
    assert create(admin, role="admin").status_code == 303
    u = db.scalar(select(User).where(User.email == "new.person@example.com"))
    assert u.role == "admin" and u.department_id is None
    r = create(admin, role="admin", email="a2@example.com", department_id=str(dept_id(db, "IT")))
    assert r.status_code == 400


@pytest.mark.parametrize("override", [
    {"password": "short"},
    {"password": "elevenchars"},
    {"role": "agent", "department_id": ""},
    {"role": "lead", "department_id": ""},
    {"role": "superuser"},
    {"email": "not-an-email"},
    {"name": "  "},
    {"role": "agent", "department_id": "9999"},
    {"email": "admin@example.com", "role": "admin"},
])
def test_create_validation(admin, db, override):
    before = db.query(User).count()
    r = create(admin, **{"department_id": str(dept_id(db, "IT")), **override})
    assert r.status_code == 400
    assert db.query(User).count() == before


def test_duplicate_email_case_insensitive(admin, db):
    r = create(admin, department_id=str(dept_id(db, "IT")), email="IT.Agent1@Example.com")
    assert r.status_code == 400 and "already exists" in r.text


# ------------------------------------------------------------------ toggle
def test_toggle_deactivates_and_blocks_login(admin, make_client, db):
    uid = db.scalar(select(User.id).where(User.email == "it.agent2@example.com"))
    other = make_client()
    login(other, "it.agent2@example.com")
    token = page_csrf(admin, "/admin/users")
    r = admin.post(f"/admin/users/{uid}/toggle", data={"csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert db.get(User, uid).is_active is False
    assert other.get("/", follow_redirects=False).status_code == 303  # existing session revoked
    assert login(make_client(), "it.agent2@example.com").status_code == 401
    admin.post(f"/admin/users/{uid}/toggle", data={"csrf_token": token})
    db.expire_all()
    assert db.get(User, uid).is_active is True


def test_admin_cannot_deactivate_self(admin, db):
    me = db.scalar(select(User).where(User.email == "admin@example.com"))
    r = admin.post(f"/admin/users/{me.id}/toggle", data={"csrf_token": page_csrf(admin, "/admin/users")})
    assert r.status_code == 400
    db.expire_all()
    assert db.get(User, me.id).is_active is True


def test_toggle_unknown_user_404(admin):
    r = admin.post("/admin/users/99999/toggle", data={"csrf_token": page_csrf(admin, "/admin/users")})
    assert r.status_code == 404


# ------------------------------------------------------------------ email log
def seed_logs(db, n_failed=1):
    t = make_ticket(db, "IT")  # queues one outbound auto_reply
    for i in range(n_failed):
        db.add(EmailLog(ticket_id=t.id, direction="outbound", kind="status_update", from_addr="a@x",
                        to_addr="b@x", subject=f"failing {i}", body_text="b", status="failed",
                        attempts=3, error="SMTP exploded"))
    db.commit()
    return t


def test_emails_list_filters_and_errors(admin, db):
    t = seed_logs(db)
    html = admin.get("/admin/emails").text
    assert "SMTP exploded" in html and t.number in html
    failed = admin.get("/admin/emails?status=failed").text
    assert "SMTP exploded" in failed and "auto_reply" not in failed.lower().replace("auto reply", "")
    inbound = admin.get("/admin/emails?direction=inbound").text
    assert "SMTP exploded" not in inbound
    assert "SMTP exploded" in admin.get("/admin/emails?direction=outbound").text
    # junk filter values are ignored, not an error
    assert admin.get("/admin/emails?status=bogus&direction=sideways").status_code == 200


def test_emails_pagination(admin, db):
    seed_logs(db, n_failed=60)
    p1 = admin.get("/admin/emails?status=failed").text
    assert p1.count("failing ") == 50 and "Page 1 of 2" in p1
    assert "status=failed&amp;page=2" in p1 or "status=failed&page=2" in p1
    p2 = admin.get("/admin/emails?status=failed&page=2").text
    assert p2.count("failing ") == 10 and "Page 2 of 2" in p2
    assert admin.get("/admin/emails?page=0").status_code == 422
