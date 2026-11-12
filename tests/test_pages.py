import pytest
from sqlalchemy import select

from app.models import Department, EmailLog, Ticket, TicketStatusHistory, User
from tests.conftest import login, make_eml, make_ticket, page_csrf


@pytest.fixture
def agent(make_client):
    c = make_client()
    login(c, "it.agent1@example.com")
    return c


@pytest.fixture
def lead(make_client):
    c = make_client()
    login(c, "it.lead@example.com")
    return c


def post(client, path, token_from="/", **data):
    data["csrf_token"] = page_csrf(client, token_from)
    return client.post(path, data=data, follow_redirects=False)


def history(db, ticket):
    return db.scalars(
        select(TicketStatusHistory).where(TicketStatusHistory.ticket_id == ticket.id).order_by(TicketStatusHistory.id)
    ).all()


def outbound(db, ticket, kind):
    return db.scalars(
        select(EmailLog).where(
            EmailLog.ticket_id == ticket.id, EmailLog.direction == "outbound", EmailLog.kind == kind
        )
    ).all()


# ------------------------------------------------------------------ dashboard / list
def test_dashboard_counts(agent, db):
    make_ticket(db, "IT")
    make_ticket(db, "IT")
    make_ticket(db, "HR")
    html = agent.get("/").text
    assert "2 total" in html


def test_admin_dashboard_dept_switch(make_client, db):
    make_ticket(db, "IT")
    make_ticket(db, "HR")
    make_ticket(db, "HR")
    c = make_client()
    login(c, "admin@example.com")
    assert "3 total" in c.get("/").text
    assert "2 total" in c.get("/?dept=HR").text


def test_list_filters(agent, db):
    a = make_ticket(db, "IT", subject="Need help printer", priority="high")
    b = make_ticket(db, "IT", subject="Need help login", priority="low")
    html = agent.get("/tickets?priority=high").text
    assert a.number in html and b.number not in html
    html = agent.get("/tickets?q=login").text
    assert b.number in html and a.number not in html
    html = agent.get("/tickets?assignee=me").text  # IT agent1 got the first-assigned ticket(s)
    assert "ticket(s)" in html
    # unknown filter values are ignored, wildcard characters are literal
    assert agent.get("/tickets?status=bogus").status_code == 200
    assert "0 ticket(s)" in agent.get("/tickets?q=%25").text


def test_list_htmx_returns_partial(agent, db):
    make_ticket(db, "IT")
    full = agent.get("/tickets").text
    part = agent.get("/tickets", headers={"HX-Request": "true"}).text
    assert "<html" in full and "<html" not in part
    assert "ticket(s)" in part


def test_list_pagination(agent, db):
    for _ in range(27):
        make_ticket(db, "IT")
    p1 = agent.get("/tickets").text
    p2 = agent.get("/tickets?page=2").text
    assert "27 ticket(s)" in p1 and "Page 1 of 2" in p1
    assert "Page 2 of 2" in p2
    assert p1.count('<td><a href="/tickets/TKT-') == 25 and p2.count('<td><a href="/tickets/TKT-') == 2


def test_triage_page(lead, agent, db):
    t = make_ticket(db, "UNCLEAR", confidence=0.3)
    html = lead.get("/triage").text
    assert t.number in html and "Route" in html
    assert agent.get("/triage").status_code == 403


# ------------------------------------------------------------------ detail
def test_detail_shows_request_classifier_conversation_timeline(agent, db):
    t = make_ticket(db, "IT", subject="Need help vpn")
    html = agent.get(f"/tickets/{t.number}").text
    assert t.number in html
    assert '<pre class="email-body">' in html
    assert "Please help with my request today." in html  # original request
    assert "Reasoning: because" in html  # classifier panel
    assert "new_request" in html and "auto_reply" in html  # conversation
    assert "Created from email" in html  # timeline


def test_detail_escapes_email_html(agent, db):
    from app.services import intake
    from tests.fakes import FakeClassifier

    res = intake.process_inbound(
        db,
        make_eml(subject="Need help <script>alert(1)</script>", body="<img src=x onerror=alert(2)>", msg_id="<xss@e.com>"),
        FakeClassifier(),
    )
    html = agent.get(f"/tickets/{res.ticket.number}").text
    assert "<script>alert(1)" not in html and "<img src=x" not in html
    assert "&lt;script&gt;" in html and "&lt;img src=x" in html


# ------------------------------------------------------------------ actions
def test_csrf_required_on_actions(agent, db):
    t = make_ticket(db, "IT")
    r = agent.post(f"/tickets/{t.number}/notes", data={"body": "x"})
    assert r.status_code == 403
    r = agent.post(f"/tickets/{t.number}/notes", data={"body": "x", "csrf_token": "nope"})
    assert r.status_code == 403
    r = agent.post(f"/tickets/{t.number}/notes", data={"body": "x"}, headers={"X-CSRF-Token": "nope"})
    assert r.status_code == 403
    assert not [h for h in history(db, t) if h.event_type == "note"]


def test_csrf_accepted_via_header(agent, db):
    t = make_ticket(db, "IT")
    token = page_csrf(agent, "/")
    r = agent.post(f"/tickets/{t.number}/notes", data={"body": "hdr"}, headers={"X-CSRF-Token": token}, follow_redirects=False)
    assert r.status_code == 303


def test_status_change_queues_email_and_shows_in_timeline(agent, db, gateway):
    t = make_ticket(db, "IT")
    n_before = len(gateway.sent)
    r = post(agent, f"/tickets/{t.number}/status", to_status="in_progress")
    assert r.status_code == 303 and r.headers["location"] == f"/tickets/{t.number}"
    db.expire_all()
    assert db.get(Ticket, t.id).status == "in_progress"
    updates = outbound(db, t, "status_update")
    assert len(updates) == 1 and updates[0].status == "sent"
    assert f"[{t.number}]" in updates[0].subject and "In progress" in updates[0].body_text
    assert n_before == 0
    # send_pending flushes every queued row, so the earlier auto_reply goes out with it
    assert any(m.subject.startswith("Re: ") and "In progress" in m.body for m in gateway.sent)
    html = agent.get(f"/tickets/{t.number}").text
    assert "open -> in_progress" in html


def test_invalid_transition_is_400_and_no_change(agent, db):
    t = make_ticket(db, "IT")
    r = post(agent, f"/tickets/{t.number}/status", to_status="closed")
    assert r.status_code == 400 and "not allowed" in r.text
    db.expire_all()
    assert db.get(Ticket, t.id).status == "open"


def test_waiting_resolved_and_reopen_send_status_emails(agent, db):
    t = make_ticket(db, "IT")
    post(agent, f"/tickets/{t.number}/status", to_status="waiting")
    post(agent, f"/tickets/{t.number}/status", to_status="resolved")
    post(agent, f"/tickets/{t.number}/status", to_status="open")
    db.expire_all()
    assert len(outbound(db, t, "status_update")) == 3
    post(agent, f"/tickets/{t.number}/status", to_status="closed")
    assert len(outbound(db, t, "status_update")) == 3  # closed sends nothing


def test_note_visible_in_timeline_and_not_emailed(agent, db):
    t = make_ticket(db, "IT")
    r = post(agent, f"/tickets/{t.number}/notes", body="checked the logs")
    assert r.status_code == 303
    assert "Internal note: checked the logs" in agent.get(f"/tickets/{t.number}").text
    assert not outbound(db, t, "agent_reply") and not outbound(db, t, "status_update")


def test_empty_note_rejected(agent, db):
    t = make_ticket(db, "IT")
    r = post(agent, f"/tickets/{t.number}/notes", body="   ")
    assert r.status_code == 400


def test_reply_emails_requester_and_moves_to_in_progress(agent, db, gateway):
    t = make_ticket(db, "IT")
    r = post(agent, f"/tickets/{t.number}/reply", body="Please restart your laptop.")
    assert r.status_code == 303
    db.expire_all()
    t2 = db.get(Ticket, t.id)
    assert t2.status == "in_progress" and t2.first_responded_at is not None
    replies = outbound(db, t, "agent_reply")
    assert len(replies) == 1 and replies[0].status == "sent"
    assert replies[0].subject.startswith("Re: [") and t.number in replies[0].subject
    assert "Please restart your laptop." in replies[0].body_text
    assert replies[0].to_addr == t.requester_email
    assert not outbound(db, t, "status_update")  # no double email for the auto transition
    assert any("Please restart" in m.body for m in gateway.sent)
    html = agent.get(f"/tickets/{t.number}").text
    assert "Please restart your laptop." in html and "Public reply sent" in html


def test_reply_threads_to_requester_message(agent, db):
    t = make_ticket(db, "IT", msg_id="<orig-1@example.com>")
    post(agent, f"/tickets/{t.number}/reply", body="Hi")
    db.expire_all()
    assert outbound(db, t, "agent_reply")[0].in_reply_to == "orig-1@example.com"


def test_mail_failure_does_not_undo_change(agent, db, gateway):
    t = make_ticket(db, "IT")
    gateway.fail = True
    r = post(agent, f"/tickets/{t.number}/reply", body="hello")
    assert r.status_code == 303
    db.expire_all()
    assert db.get(Ticket, t.id).status == "in_progress"
    row = outbound(db, t, "agent_reply")[0]
    assert row.status == "queued" and row.attempts == 1 and row.error


def test_assign_me_and_to_colleague_and_cross_dept_rejected(agent, db):
    t = make_ticket(db, "IT")
    me = db.scalar(select(User).where(User.email == "it.agent1@example.com"))
    other = db.scalar(select(User).where(User.email == "it.agent2@example.com"))
    hr_user = db.scalar(select(User).where(User.email == "hr.agent1@example.com"))

    assert post(agent, f"/tickets/{t.number}/assign", assignee_id=str(other.id)).status_code == 303
    db.expire_all()
    assert db.get(Ticket, t.id).assignee_id == other.id
    assert post(agent, f"/tickets/{t.number}/assign", assignee_id="me").status_code == 303
    db.expire_all()
    assert db.get(Ticket, t.id).assignee_id == me.id
    assert post(agent, f"/tickets/{t.number}/assign", assignee_id=str(hr_user.id)).status_code == 400
    assert post(agent, f"/tickets/{t.number}/assign", assignee_id="abc").status_code == 400
    assert any(h.event_type == "assignment" and "Assigned to" in (h.note or "") for h in history(db, t))


def test_priority_change_recomputes_sla_and_marks_override(agent, db):
    t = make_ticket(db, "IT", priority="medium")
    old_due = t.sla_due_at
    assert post(agent, f"/tickets/{t.number}/priority", priority="urgent").status_code == 303
    db.expire_all()
    t2 = db.get(Ticket, t.id)
    assert t2.priority == "urgent" and t2.classification_overridden is True
    assert t2.sla_due_at < old_due
    assert any(h.event_type == "priority_change" and h.note == "medium -> urgent" for h in history(db, t))
    assert post(agent, f"/tickets/{t.number}/priority", priority="bogus").status_code == 400


def test_lead_routes_triage_ticket(lead, db, gateway):
    t = make_ticket(db, "UNCLEAR", confidence=0.2)
    hr = db.scalar(select(Department).where(Department.code == "IT"))
    r = post(lead, f"/tickets/{t.number}/department", department_id=str(hr.id))
    assert r.status_code == 303
    db.expire_all()
    t2 = db.get(Ticket, t.id)
    assert t2.department_id == hr.id and t2.status == "open" and t2.assignee_id is not None
    assert t2.classification_overridden is True and t2.escalation_level == 0
    assert any(h.event_type == "department_change" and h.note == "TRIAGE -> IT" for h in history(db, t))
    assert len(outbound(db, t, "status_update")) == 1


def test_status_change_on_triage_ticket_requires_department(lead, db):
    t = make_ticket(db, "UNCLEAR", confidence=0.2)
    r = post(lead, f"/tickets/{t.number}/status", to_status="open")
    assert r.status_code == 400
    db.expire_all()
    assert db.get(Ticket, t.id).status == "triage"


def test_reroute_to_other_department_removes_agent_access(lead, db):
    t = make_ticket(db, "IT")
    hr = db.scalar(select(Department).where(Department.code == "HR"))
    assert post(lead, f"/tickets/{t.number}/department", department_id=str(hr.id)).status_code == 303
    assert lead.get(f"/tickets/{t.number}").status_code == 404
    assert post(lead, f"/tickets/{t.number}/department", department_id=str(hr.id)).status_code == 404


def test_closed_ticket_rejects_reply(agent, db):
    t = make_ticket(db, "IT")
    for s in ("in_progress", "resolved", "closed"):
        post(agent, f"/tickets/{t.number}/status", to_status=s)
    assert post(agent, f"/tickets/{t.number}/reply", body="late").status_code == 400
