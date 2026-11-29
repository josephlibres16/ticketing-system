import logging

from app.main import create_app
from app.services import outbox
from sqlalchemy import select

from app.models import EmailLog
from tests.conftest import login, make_eml, make_ticket


def test_404_for_anonymous_renders_without_login(make_client):
    r = make_client().get("/definitely/not/here", follow_redirects=False)
    assert r.status_code == 404
    assert "Page not found" in r.text and "<html" in r.text
    assert "Traceback" not in r.text


def test_404_for_logged_in_and_scoped_ticket(make_client, db):
    t = make_ticket(db, "HR")
    c = make_client()
    login(c, "it.agent1@example.com")
    r = c.get(f"/tickets/{t.number}")
    assert r.status_code == 404 and "Page not found" in r.text


def test_500_is_generic_and_does_not_leak(make_client):
    from fastapi.testclient import TestClient

    app = create_app()

    @app.get("/boom")
    def boom():
        raise RuntimeError("secret-internal-detail")

    r = TestClient(app, raise_server_exceptions=False).get("/boom")
    assert r.status_code == 500
    assert "Something went wrong" in r.text
    assert "secret-internal-detail" not in r.text and "Traceback" not in r.text


def test_logging_is_idempotent_stdout():
    root = logging.getLogger()
    create_app()
    create_app()
    marked = [h for h in root.handlers if getattr(h, "_ticketing_stdout_handler", False)]
    assert len(marked) == 1 and root.level == logging.INFO
    fmt = marked[0].formatter._fmt
    assert "%(asctime)s" in fmt and "%(levelname)s" in fmt and "%(name)s" in fmt


def test_outbox_failed_only_after_fifth_attempt(db, classifier, gateway):
    from datetime import timedelta

    from app.db import utcnow
    from app.services import intake

    intake.process_inbound(db, make_eml(), classifier, gateway)
    gateway.fail = True
    now = utcnow()
    for expected in ("queued", "queued", "queued", "queued", "failed"):
        outbox.send_pending(db, gateway, now)
        now += timedelta(hours=3)  # past every backoff step
        row = db.scalar(select(EmailLog).where(EmailLog.direction == "outbound"))
        assert row.status == expected
    assert row.attempts == 5 and row.error
    gateway.fail = False
    assert outbox.send_pending(db, gateway, now) == 0  # failed rows are not retried again
    assert db.scalar(select(EmailLog).where(EmailLog.direction == "outbound")).attempts == 5
