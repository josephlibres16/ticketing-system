import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app import cli, scheduler
from app.config import Settings, get_settings
from app.mail.base import RawInbound
from app.mail.console import ConsoleGateway
from app.models import EmailLog, Ticket
from tests.conftest import make_eml, make_ticket
from tests.fakes import FakeClassifier, FakeGateway, make_classification


@pytest.fixture
def sf(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def test_poll_processes_marks_and_sends(sf, db, gateway):
    gateway.inbox = [RawInbound(make_eml(msg_id="<a@x>"), gmail_id="g1", thread_id="t1")]
    r = scheduler.run_tick("poll", session_factory=sf, gateway=gateway, classifier=FakeClassifier())
    assert r == {"created": 1, "sent": 1}
    assert gateway.processed == ["g1"] and len(gateway.sent) == 1
    # same message delivered again (e.g. marking failed earlier): duplicate, still marked, nothing sent
    gateway.inbox = [RawInbound(make_eml(msg_id="<a@x>"), gmail_id="g1", thread_id="t1")]
    r = scheduler.run_tick("poll", session_factory=sf, gateway=gateway, classifier=FakeClassifier())
    assert r == {"duplicate": 1, "sent": 0}
    assert db.query(Ticket).count() == 1


def test_poll_error_leaves_message_unmarked(sf, db, gateway):
    class Boom:
        def classify(self, email):
            raise RuntimeError("nope")

    gateway.inbox = [
        RawInbound(make_eml(msg_id="<bad@x>"), gmail_id="g1"),
        RawInbound(make_eml(msg_id="<ok@x>", frm="Bob <bob@example.com>"), gmail_id="g2"),
    ]
    good = FakeClassifier(make_classification("IT", 0.95))

    class Switch:
        def classify(self, email):
            return Boom().classify(email) if email.sender == "alice@example.com" else good.classify(email)

    r = scheduler.run_tick("poll", session_factory=sf, gateway=gateway, classifier=Switch())
    assert r["error"] == 1 and r["created"] == 1
    assert gateway.processed == ["g2"]


def test_poll_with_console_backend_fetches_nothing_but_sends_pending(sf, db):
    t = make_ticket(db, "IT")  # queues an auto-reply
    assert db.query(EmailLog).filter_by(direction="outbound", status="queued").count() == 1
    r = scheduler.run_tick("poll", session_factory=sf, gateway=ConsoleGateway(), classifier=FakeClassifier())
    assert r == {"sent": 1}
    db.expire_all()
    assert db.query(EmailLog).filter_by(direction="outbound", status="logged").count() == 1


def test_escalate_job_runs_rules_and_sends(sf, db, gateway):
    t = make_ticket(db, "IT", priority="urgent")  # heads-up queued at creation
    r = scheduler.run_tick("escalate", session_factory=sf, gateway=gateway)
    assert {"E1", "E2", "E3", "E4", "E5", "sent"} <= set(r)
    assert r["sent"] >= 2  # auto-reply + urgent heads-up


def test_job_lock_prevents_overlap_and_is_released(sf, gateway):
    lock = scheduler._locks["poll"]
    assert lock.acquire(blocking=False)
    try:
        assert scheduler.run_tick("poll", session_factory=sf, gateway=gateway) == {"skipped": True}
        # the other job is independent
        assert "skipped" not in scheduler.run_tick("escalate", session_factory=sf, gateway=gateway)
    finally:
        lock.release()

    class Broken(FakeGateway):
        def fetch_new(self):
            raise RuntimeError("gmail down")

    r = scheduler.run_tick("poll", session_factory=sf, gateway=Broken())
    assert "gmail down" in r["error"]
    assert not lock.locked()  # released after the failure


def test_unknown_job_rejected():
    with pytest.raises(ValueError):
        scheduler.run_tick("nope")


# ------------------------------------------------------------------ /internal/tick
def test_tick_endpoint_token_check(make_client, monkeypatch):
    calls = []
    monkeypatch.setattr("app.routers.internal.run_tick", lambda job: calls.append(job) or {"ok": job})
    token = get_settings().INTERNAL_TICK_TOKEN.get_secret_value()
    c = make_client()
    assert c.post("/internal/tick").status_code == 401
    assert c.post("/internal/tick", headers={"X-Tick-Token": "wrong"}).status_code == 401
    assert c.post("/internal/tick", headers={"X-Tick-Token": ""}).status_code == 401
    assert calls == []
    r = c.post("/internal/tick", headers={"X-Tick-Token": token})
    assert r.status_code == 200
    assert r.json() == {"poll": {"ok": "poll"}, "escalate": {"ok": "escalate"}}
    assert calls == ["poll", "escalate"]
    assert c.get("/internal/tick").status_code == 405


def test_tick_rejects_empty_configured_token(make_client, monkeypatch):
    monkeypatch.setattr("app.routers.internal.get_settings", lambda: Settings(INTERNAL_TICK_TOKEN=""))
    assert make_client().post("/internal/tick", headers={"X-Tick-Token": ""}).status_code == 401


# ------------------------------------------------------------------ scheduler wiring
def test_build_scheduler_registers_both_jobs():
    s = scheduler.build_scheduler(Settings(POLL_INTERVAL_SECONDS=45, ESCALATION_INTERVAL_SECONDS=200))
    assert not s.running
    s.start(paused=True)
    try:
        jobs = {j.id: j for j in s.get_jobs()}
        assert set(jobs) == {"poll", "escalate"}
        assert jobs["poll"].trigger.interval.total_seconds() == 45
        assert jobs["escalate"].trigger.interval.total_seconds() == 200
        assert all(j.max_instances == 1 and j.coalesce for j in jobs.values())
    finally:
        s.shutdown(wait=False)


@pytest.mark.parametrize("enabled", [True, False])
def test_lifespan_starts_scheduler_only_when_enabled(monkeypatch, enabled):
    from app import main

    monkeypatch.setattr(main, "get_settings", lambda: Settings(SCHEDULER_ENABLED=enabled))
    app = main.create_app()
    with TestClient(app):
        sched = getattr(app.state, "scheduler", None)
        if enabled:
            assert sched is not None and sched.running
        else:
            assert sched is None
    if enabled:
        assert not sched.running


# ------------------------------------------------------------------ CLI
@pytest.mark.parametrize("cmd", ["poll", "escalate"])
def test_cli_poll_and_escalate(cmd, sf, gateway, monkeypatch, capsys):
    monkeypatch.setattr(scheduler, "SessionLocal", sf)
    monkeypatch.setattr(scheduler, "get_gateway", lambda settings: gateway)
    assert cli.main([cmd]) == 0
    assert capsys.readouterr().out.startswith(f"{cmd}: ")
