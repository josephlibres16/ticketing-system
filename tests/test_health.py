"""Failed jobs, admin alerts, poison parking, retention, admin health routes (SPEC 11.2, 11.3)."""
from datetime import timedelta

import pytest
from google.auth.exceptions import RefreshError
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app import scheduler
from app.db import utcnow
from app.mail.base import RawInbound
from app.models import AdminAlert, EmailLog, FailedJob, Ticket, TriageLog
from app.services import health
from tests.conftest import login, make_eml, make_ticket, page_csrf
from tests.fakes import FakeClassifier, make_classification


@pytest.fixture
def sf(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Flaky:
    """Classifier that raises while `broken` is set."""

    def __init__(self):
        self.broken = True
        self.ok = FakeClassifier(make_classification("IT", 0.95))

    def classify(self, email):
        if self.broken:
            raise RuntimeError("classifier exploded")
        return self.ok.classify(email)


def alert_mails(db):
    db.expire_all()
    return db.scalars(select(EmailLog).where(EmailLog.kind == "alert")).all()


def alerts(db):
    db.expire_all()
    return {a.key: a for a in db.scalars(select(AdminAlert))}


def tick_poll(sf, gateway, classifier, gmail_id="g1", msg_id="<p1@x>"):
    gateway.inbox = [RawInbound(make_eml(msg_id=msg_id), gmail_id=gmail_id)]
    return scheduler.run_tick("poll", session_factory=sf, gateway=gateway, classifier=classifier)


# ------------------------------------------------------------------ poison parking
def test_poison_message_parked_on_third_failure_and_excluded_from_next_fetch(sf, db, gateway):
    clf = Flaky()
    for n in (1, 2):
        tick_poll(sf, gateway, clf)
        db.expire_all()
        assert db.scalar(select(FailedJob)).attempts == n
        assert "g1" not in gateway.failed_ids
    tick_poll(sf, gateway, clf)
    db.expire_all()
    job = db.scalar(select(FailedJob))
    assert job.fingerprint == "intake:g1" and job.attempts == 3 and job.status == "open"
    assert "g1" in gateway.failed_ids  # parked
    a = alerts(db)["intake_failed"]
    assert a.status == "open" and a.last_emailed_at is not None
    assert len(alert_mails(db)) >= 1  # intake_failed is emailed to admins
    # parked message no longer comes back
    gateway.inbox = [RawInbound(make_eml(msg_id="<p1@x>"), gmail_id="g1")]
    assert gateway.fetch_new() == []
    assert db.query(Ticket).count() == 0
    assert "classifier exploded" in job.error and job.error_type == "RuntimeError"


def test_success_resolves_failed_job_and_intake_alert(sf, db, gateway):
    clf = Flaky()
    for _ in range(3):
        tick_poll(sf, gateway, clf)
    clf.broken = False
    gateway.failed_ids.clear()  # as the admin retry would (unmark_failed)
    r = tick_poll(sf, gateway, clf)
    assert r["created"] == 1
    db.expire_all()
    assert db.scalar(select(FailedJob)).status == "resolved"
    assert alerts(db)["intake_failed"].status == "resolved"


def test_failed_job_reopens_after_resolve(db):
    exc = RuntimeError("x")
    health.record_failure(db, "intake", "g9", exc)
    health.record_failure(db, "intake", "g9", exc)
    assert health.resolve(db, "intake:g9")
    row = health.record_failure(db, "intake", "g9", exc)
    assert row.status == "open" and row.attempts == 1
    assert db.query(FailedJob).count() == 1


def test_error_text_is_capped(db):
    row = health.record_failure(db, "poll", None, RuntimeError("e" * 5000))
    assert len(row.error) == 1000 and row.fingerprint == "job:poll"


# ------------------------------------------------------------------ alerts
def test_alert_coalescing_one_row_count_increments(db):
    for _ in range(4):
        health.raise_alert(db, "outbound_failed", "m")
    rows = db.scalars(select(AdminAlert)).all()
    assert len(rows) == 1 and rows[0].count == 4
    health.resolve_alert(db, "outbound_failed")
    health.raise_alert(db, "outbound_failed", "m")
    db.expire_all()
    assert db.scalar(select(AdminAlert)).count == 1 and db.scalar(select(AdminAlert)).status == "open"


def test_emailed_alert_rate_limited_to_once_per_six_hours(db):
    t0 = utcnow()
    health.raise_alert(db, "intake_failed", "m", t0)
    n = len(alert_mails(db))
    assert n >= 1
    health.raise_alert(db, "intake_failed", "m", t0 + timedelta(hours=5))
    assert len(alert_mails(db)) == n
    health.raise_alert(db, "intake_failed", "m", t0 + timedelta(hours=7))
    assert len(alert_mails(db)) == 2 * n


def test_alert_recorded_even_if_queueing_its_email_fails(db, monkeypatch):
    """Regression: a failing alert email (e.g. template error) rolled back the alert row too."""
    def boom(*a, **k):
        raise RuntimeError("template broke")

    monkeypatch.setattr(health, "_email_admins", boom)
    health.raise_alert(db, "intake_failed", "m")  # must not raise
    a = alerts(db)["intake_failed"]
    assert a.status == "open" and a.count == 1 and a.last_emailed_at is None
    assert not alert_mails(db)


@pytest.mark.parametrize("key", ["gmail_auth", "poll_failing", "outbound_failed"])
def test_mail_channel_alerts_never_email(db, key):
    health.raise_alert(db, key, "m")
    assert alerts(db)[key].last_emailed_at is None
    assert not alert_mails(db)


def test_poll_failing_after_three_and_auto_resolved(sf, db, gateway):
    gateway.fail_exc = RefreshError("invalid_grant")
    for _ in range(3):
        r = scheduler.run_tick("poll", session_factory=sf, gateway=gateway, classifier=FakeClassifier())
        assert "error" in r
    a = alerts(db)
    assert a["poll_failing"].status == "open" and a["gmail_auth"].status == "open"
    assert not alert_mails(db)
    gateway.fail_exc = None
    r = scheduler.run_tick("poll", session_factory=sf, gateway=gateway, classifier=FakeClassifier())
    assert "error" not in r
    a = alerts(db)
    assert a["poll_failing"].status == "resolved" and a["gmail_auth"].status == "resolved"
    assert db.scalar(select(FailedJob).where(FailedJob.fingerprint == "job:poll")).status == "resolved"
    assert scheduler.last_success()["poll"] is not None


def test_escalate_failing_after_two_emails_admins_then_resolves(sf, db, gateway, monkeypatch):
    def boom(db_, now):
        raise RuntimeError("escalation bug")

    monkeypatch.setattr(scheduler, "run_escalations", boom)
    scheduler.run_tick("escalate", session_factory=sf, gateway=gateway)
    assert "escalate_failing" not in alerts(db)
    scheduler.run_tick("escalate", session_factory=sf, gateway=gateway)
    assert alerts(db)["escalate_failing"].status == "open"
    assert len(alert_mails(db)) >= 1
    monkeypatch.undo()
    scheduler.run_tick("escalate", session_factory=sf, gateway=gateway)
    assert alerts(db)["escalate_failing"].status == "resolved"


def test_gmail_auth_not_resolved_by_poll_that_tripped_it_again(sf, db, gateway):
    health.raise_alert(db, "gmail_auth", "m", utcnow() - timedelta(hours=1))
    make_ticket(db, "IT")  # queues an auto_reply
    gateway.fail_exc = None
    # fetch works, but sending raises a channel error: alert must stay open
    gateway.send = lambda msg: (_ for _ in ()).throw(RefreshError("invalid_grant"))
    scheduler.run_tick("poll", session_factory=sf, gateway=gateway, classifier=FakeClassifier())
    assert alerts(db)["gmail_auth"].status == "open"


# ------------------------------------------------------------------ retention
def test_purge_old(db):
    now = utcnow()
    db.add_all([
        TriageLog(created_at=now - timedelta(days=91), source="llm", prompt_version="v", prompt_hash="h",
                  input_hash="i", input_chars=1, parsed_ok=True, latency_ms=1, needs_triage=False),
        TriageLog(created_at=now - timedelta(days=10), source="llm", prompt_version="v", prompt_hash="h",
                  input_hash="i", input_chars=1, parsed_ok=True, latency_ms=1, needs_triage=False),
        FailedJob(fingerprint="old", job="poll", status="resolved", attempts=1, error_type="E", error="e",
                  first_failed_at=now, last_failed_at=now, resolved_at=now - timedelta(days=31)),
        FailedJob(fingerprint="new", job="poll", status="dismissed", attempts=1, error_type="E", error="e",
                  first_failed_at=now, last_failed_at=now, resolved_at=now - timedelta(days=2)),
        FailedJob(fingerprint="open", job="poll", status="open", attempts=1, error_type="E", error="e",
                  first_failed_at=now - timedelta(days=90), last_failed_at=now - timedelta(days=90)),
    ])
    db.commit()
    assert health.purge_old(db, now) == {"triage_logs": 1, "failed_jobs": 1}
    assert db.query(TriageLog).count() == 1
    assert sorted(j.fingerprint for j in db.query(FailedJob)) == ["new", "open"]


# ------------------------------------------------------------------ admin routes
@pytest.fixture
def admin(make_client):
    c = make_client()
    login(c, "admin@example.com")
    return c


def post(client, path, **data):
    data["csrf_token"] = page_csrf(client, "/")
    return client.post(path, data=data, follow_redirects=False)


def _failed_email(db, age_days=0):
    t = make_ticket(db, "IT")
    row = db.scalar(select(EmailLog).where(EmailLog.ticket_id == t.id, EmailLog.kind == "auto_reply"))
    row.status, row.attempts, row.error = "failed", 5, "boom"
    row.created_at = utcnow() - timedelta(days=age_days)
    db.commit()
    return row


def test_health_page_and_banner_admin_only(admin, make_client, db):
    health.raise_alert(db, "outbound_failed", "An outbound email failed permanently")
    page = admin.get("/admin/health")
    assert page.status_code == 200 and "outbound_failed" in page.text and "Acknowledge" in page.text
    assert "1 system alert" in admin.get("/").text
    agent = make_client()
    login(agent, "it.agent1@example.com")
    assert agent.get("/admin/health").status_code == 403
    assert "system alert" not in agent.get("/").text


def test_health_endpoints_admin_only_and_csrf(admin, make_client, db):
    health.raise_alert(db, "outbound_failed", "m")
    job = health.record_failure(db, "intake", "g1", RuntimeError("x"))
    row = _failed_email(db)
    agent = make_client()
    login(agent, "it.agent1@example.com")
    paths = [
        f"/admin/health/alerts/{alerts(db)['outbound_failed'].id}/acknowledge",
        f"/admin/health/jobs/{job.id}/retry", f"/admin/health/jobs/{job.id}/dismiss",
        f"/admin/emails/{row.id}/retry", "/admin/emails/retry-failed",
    ]
    token = page_csrf(agent, "/")
    for p in paths:
        assert agent.post(p, data={"csrf_token": token}).status_code == 403  # not admin
        assert admin.post(p).status_code == 403  # admin but no CSRF token
    db.expire_all()
    assert db.get(EmailLog, row.id).status == "failed"
    assert alerts(db)["outbound_failed"].status == "open"


def test_acknowledge_resolves_alert(admin, db):
    health.raise_alert(db, "outbound_failed", "m")
    a = alerts(db)["outbound_failed"]
    assert post(admin, f"/admin/health/alerts/{a.id}/acknowledge").status_code == 303
    assert alerts(db)["outbound_failed"].status == "resolved"


def test_retry_failed_email_resets_status_and_sends(admin, db, gateway):
    row = _failed_email(db)
    assert post(admin, f"/admin/emails/{row.id}/retry").status_code == 303
    db.expire_all()
    r = db.get(EmailLog, row.id)
    assert r.status == "sent" and r.attempts == 1 and r.error is None


def test_retry_failed_email_ignores_non_failed(admin, db):
    t = make_ticket(db, "IT")
    row = db.scalar(select(EmailLog).where(EmailLog.ticket_id == t.id, EmailLog.kind == "auto_reply"))
    row.status = "sent"
    db.commit()
    assert post(admin, f"/admin/emails/{row.id}/retry").status_code == 303
    db.expire_all()
    assert db.get(EmailLog, row.id).attempts == 0 and db.get(EmailLog, row.id).status == "sent"


def test_retry_all_failed_only_last_seven_days(admin, db):
    fresh = _failed_email(db, age_days=1)
    old = _failed_email(db, age_days=9)
    assert post(admin, "/admin/emails/retry-failed").status_code == 303
    db.expire_all()
    assert db.get(EmailLog, fresh.id).status == "sent"
    assert db.get(EmailLog, old.id).status == "failed"


def test_job_retry_success_resolves_and_unparks(admin, db, gateway, monkeypatch):
    job = health.record_failure(db, "intake", "g7", RuntimeError("x"))
    health.raise_alert(db, "intake_failed", "m")
    gateway.messages["g7"] = RawInbound(make_eml(msg_id="<r7@x>"), gmail_id="g7")
    gateway.failed_ids.add("g7")
    from app.routers import admin as admin_router

    monkeypatch.setattr(admin_router, "get_classifier", lambda s: FakeClassifier(make_classification("IT", 0.95)))
    assert post(admin, f"/admin/health/jobs/{job.id}/retry").status_code == 303
    db.expire_all()
    assert db.get(FailedJob, job.id).status == "resolved"
    assert db.query(Ticket).count() == 1
    assert "g7" in gateway.processed and "g7" not in gateway.failed_ids
    assert alerts(db)["intake_failed"].status == "resolved"


def test_job_retry_failure_increments_attempts(admin, db, gateway, monkeypatch):
    job = health.record_failure(db, "intake", "g8", RuntimeError("x"))
    gateway.messages["g8"] = RawInbound(make_eml(msg_id="<r8@x>"), gmail_id="g8")
    from app.routers import admin as admin_router

    monkeypatch.setattr(admin_router, "get_classifier", lambda s: Flaky())
    assert post(admin, f"/admin/health/jobs/{job.id}/retry").status_code == 303
    db.expire_all()
    j = db.get(FailedJob, job.id)
    assert j.status == "open" and j.attempts == 2
    assert "Retry failed" in admin.get("/admin/health").text


def test_job_dismiss(admin, db):
    job = health.record_failure(db, "intake", "g5", RuntimeError("x"))
    health.raise_alert(db, "intake_failed", "m")
    assert post(admin, f"/admin/health/jobs/{job.id}/dismiss").status_code == 303
    db.expire_all()
    j = db.get(FailedJob, job.id)
    assert j.status == "dismissed" and j.resolved_at is not None
    assert alerts(db)["intake_failed"].status == "resolved"  # no open intake rows left


def test_healthz_reports_last_success(sf, gateway, make_client):
    scheduler.run_tick("escalate", session_factory=sf, gateway=gateway)
    body = make_client().get("/healthz").json()
    assert body["status"] == "ok" and body["last_escalate_ok"] is not None
    assert "last_poll_ok" in body
