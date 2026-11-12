from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.models import TicketStatusHistory, User
from app.services import stats
from tests.conftest import login, make_ticket

NOW = datetime(2026, 11, 16, 10, 0, tzinfo=timezone.utc)  # 18:00 Mon Nov 16 in Manila


def user(db, email):
    return db.scalar(select(User).where(User.email == email))


def build(db):
    """IT: t1 overdue+escalated, t2 breached+overridden, t4 resolved. HR: t3 resolved. t5 in triage."""
    t1 = make_ticket(db, "IT")
    t1.created_at = NOW - timedelta(days=2)
    t1.sla_due_at = NOW - timedelta(hours=1)
    t1.escalation_level = 1

    t2 = make_ticket(db, "IT")
    t2.status = "in_progress"
    t2.created_at = NOW - timedelta(days=1)
    t2.sla_due_at = NOW + timedelta(days=1)
    t2.sla_breached = True
    t2.classification_overridden = True
    t2.predicted_department_code = "HR"  # classifier said HR; an agent moved it to IT

    t3 = make_ticket(db, "HR")
    t3.status = "resolved"
    t3.created_at = NOW - timedelta(days=3)
    t3.first_responded_at = t3.created_at + timedelta(hours=2)
    t3.resolved_at = t3.created_at + timedelta(hours=10)
    t3.sla_due_at = NOW - timedelta(days=1)  # past due but resolved: not overdue

    t4 = make_ticket(db, "IT")
    t4.status = "resolved"
    t4.created_at = NOW - timedelta(days=1)
    t4.first_responded_at = t4.created_at + timedelta(hours=4)
    t4.resolved_at = t4.created_at + timedelta(hours=20)

    t5 = make_ticket(db, "IT", confidence=0.3)  # triage
    t5.created_at = NOW - timedelta(hours=1)
    t5.sla_due_at = NOW + timedelta(days=3)
    db.commit()
    return t1, t2, t3, t4, t5


def test_admin_numbers(db):
    build(db)
    s = stats.dashboard_counts(db, user(db, "admin@example.com"), now=NOW)
    assert s["total"] == 5
    assert s["by_status"]["open"] == 1 and s["by_status"]["in_progress"] == 1
    assert s["by_status"]["resolved"] == 2 and s["by_status"]["triage"] == 1
    assert sum(s["by_priority"].values()) == 3  # active: t1, t2, t5 (triage)
    assert s["overdue"] == 2  # t1 (past sla_due_at) + t2 (sla_breached); resolved/future ones excluded
    assert s["escalated"] == 1
    assert s["avg_first_response_hours"] == 3.0  # (2 + 4) / 2
    assert s["avg_resolution_hours"] == 15.0  # (10 + 20) / 2
    # routed LLM tickets: t1, t2, t3, t4 (t5 is triage); only t2 was overridden
    ra = s["routing_accuracy"]
    assert (ra["total"], ra["kept"], ra["percent"], ra["display"]) == (4, 3, 75, "75%")


def test_scope_and_dept_switch(db):
    build(db)
    agent = stats.dashboard_counts(db, user(db, "it.agent1@example.com"), now=NOW)
    assert agent["total"] == 3  # t1, t2, t4 (no triage, no HR)
    assert agent["overdue"] == 2
    assert agent["avg_resolution_hours"] == 20.0
    hr = stats.dashboard_counts(db, user(db, "admin@example.com"), "hr", now=NOW)
    assert hr["selected_dept"] == "HR" and hr["total"] == 1
    assert hr["avg_first_response_hours"] == 2.0
    ignored = stats.dashboard_counts(db, user(db, "admin@example.com"), "NOPE", now=NOW)
    assert ignored["selected_dept"] is None and ignored["total"] == 5


def test_priority_only_override_does_not_count_against_routing(db):
    t = make_ticket(db, "IT")
    t.priority = "high"
    t.classification_overridden = True  # set_priority marks this, but the department is still the AI's
    db.commit()
    ra = stats.dashboard_counts(db, user(db, "admin@example.com"), now=NOW)["routing_accuracy"]
    assert (ra["total"], ra["kept"]) == (1, 1)


def test_triaged_then_routed_ticket_is_not_ai_routed(db):
    t = make_ticket(db, "IT", confidence=0.3)
    t.department_id = 1
    t.status = "open"
    t.classification_overridden = True
    db.add(TicketStatusHistory(ticket_id=t.id, event_type="department_change", actor_label="x", note="TRIAGE -> IT"))
    db.commit()
    s = stats.dashboard_counts(db, user(db, "admin@example.com"), now=NOW)
    assert s["routing_accuracy"]["total"] == 0 and s["routing_accuracy"]["display"] == "n/a"


def test_empty_database(db):
    s = stats.dashboard_counts(db, user(db, "admin@example.com"), now=NOW)
    assert s["total"] == 0 and s["overdue"] == 0 and s["escalated"] == 0
    assert s["avg_first_response_hours"] is None and s["avg_resolution_hours"] is None
    assert s["routing_accuracy"]["display"] == "n/a"
    assert len(s["daily"]) == 7 and all(d["created"] == d["resolved"] == 0 for d in s["daily"])


def test_daily_series_manila_dates():
    created = [
        datetime(2026, 11, 15, 17, 0, tzinfo=timezone.utc),  # 01:00 Nov 16 Manila
        datetime(2026, 11, 15, 15, 59, tzinfo=timezone.utc),  # 23:59 Nov 15 Manila
        datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc),  # outside the 7-day window
    ]
    resolved = [datetime(2026, 11, 10, 3, 0, tzinfo=timezone.utc)]  # 11:00 Nov 10 Manila (first day)
    series = stats.daily_series(created, resolved, NOW, "Asia/Manila")
    assert [d["day"] for d in series] == [f"2026-11-{n}" for n in range(10, 17)]
    by_day = {d["day"]: d for d in series}
    assert by_day["2026-11-16"]["created"] == 1
    assert by_day["2026-11-15"]["created"] == 1
    assert by_day["2026-11-10"]["resolved"] == 1
    assert sum(d["created"] for d in series) == 2
    assert set(series[0]) >= {"day", "created", "resolved"}


def test_daily_in_dashboard_counts(db):
    build(db)
    s = stats.dashboard_counts(db, user(db, "admin@example.com"), now=NOW)
    by_day = {d["day"]: d for d in s["daily"]}
    assert by_day["2026-11-16"]["created"] == 1  # t5
    assert by_day["2026-11-15"]["created"] == 2  # t2, t4 (10:00 UTC = 18:00 Manila)
    assert by_day["2026-11-14"]["created"] == 1  # t1
    assert by_day["2026-11-14"]["resolved"] == 1  # t3 resolved 10h after Nov 13 10:00 UTC
    assert by_day["2026-11-16"]["resolved"] == 1  # t4 resolved 06:00 UTC Nov 16 = 14:00 Manila
    assert s["daily_max"] == 2


def test_dashboard_page_renders_new_sections(make_client, db):
    build(db)
    c = make_client()
    login(c, "admin@example.com")
    html = c.get("/").text
    for text in ("Overdue", "Escalated", "Avg first response", "AI routing accuracy", "created vs resolved"):
        assert text in html
    assert 'id="trend-table"' in html and html.count("data-created=") == 7
    assert "5 total" in html
