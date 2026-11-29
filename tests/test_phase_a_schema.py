"""Phase A schema (SPEC 11.0): constraints and the 0002 migration (upgrade and downgrade)."""
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from app.models import AdminAlert, EmailLog, FailedJob, TriageLog

ROOT = Path(__file__).resolve().parent.parent


def _row(**kw):
    base = dict(
        direction="outbound", kind="auto_reply", from_addr="a@example.com", to_addr="b@example.com",
        subject="s", body_text="b", status="queued", attempts=0,
    )
    base.update(kw)
    return EmailLog(**base)


def test_dedupe_key_unique_and_nulls_allowed(db):
    db.add_all([_row(), _row(), _row(dedupe_key="auto:1")])
    db.commit()  # many NULLs are fine
    db.add(_row(dedupe_key="auto:1"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_new_status_and_kinds_accepted(db):
    db.add_all([_row(status="sending"), _row(kind="alert"), _row(kind="sla_reminder")])
    db.commit()
    db.add(_row(status="bogus"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_new_tables_constraints(db):
    db.add(FailedJob(fingerprint="job:poll", job="poll", status="open", attempts=1, error_type="X", error="e"))
    db.add(AdminAlert(key="gmail_auth", status="open", message="m", count=1))
    db.commit()
    db.add(FailedJob(fingerprint="job:poll", job="poll", status="open", attempts=1, error_type="X", error="e"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.add(FailedJob(fingerprint="x", job="nope", status="open", attempts=1, error_type="X", error="e"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.add(TriageLog(
        source="bogus", prompt_version="v", prompt_hash="h", input_hash="i", input_chars=1,
        parsed_ok=True, latency_ms=1, needs_triage=False,
    ))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def _alembic(tmp_path, monkeypatch):
    from app.config import get_settings

    url = f"sqlite:///{(tmp_path / 'mig.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    return cfg, url


def test_migration_0002_upgrade_downgrade(tmp_path, monkeypatch):
    from app.config import get_settings

    cfg, url = _alembic(tmp_path, monkeypatch)
    try:
        command.upgrade(cfg, "0001")
        eng = create_engine(url)
        with eng.begin() as c:  # a pre-migration outbound row must survive with NULL dedupe_key
            c.execute(text(
                "INSERT INTO email_log (direction, kind, from_addr, to_addr, subject, body_text, status, attempts, created_at) "
                "VALUES ('outbound','auto_reply','a@x','b@x','s','b','sent',1,'2026-01-01 00:00:00')"
            ))
        command.upgrade(cfg, "head")
        insp = inspect(eng)
        assert {"failed_jobs", "admin_alerts", "triage_logs"} <= set(insp.get_table_names())
        cols = {c["name"] for c in insp.get_columns("email_log")}
        assert {"dedupe_key", "next_attempt_at", "last_attempt_at"} <= cols
        assert "sla_reminder_sent_at" in {c["name"] for c in insp.get_columns("tickets")}
        with eng.begin() as c:
            c.execute(text(
                "INSERT INTO email_log (direction, kind, from_addr, to_addr, subject, body_text, status, attempts, created_at) "
                "VALUES ('outbound','alert','a@x','b@x','s','b','sending',0,'2026-01-01 00:00:00')"
            ))
            assert c.execute(text("SELECT count(*) FROM email_log WHERE dedupe_key IS NULL")).scalar() == 2

        command.downgrade(cfg, "0001")
        eng2 = create_engine(url)
        insp = inspect(eng2)
        assert not ({"failed_jobs", "admin_alerts", "triage_logs"} & set(insp.get_table_names()))
        assert "dedupe_key" not in {c["name"] for c in insp.get_columns("email_log")}
        assert "sla_reminder_sent_at" not in {c["name"] for c in insp.get_columns("tickets")}
        with eng2.begin() as c:
            assert c.execute(text("SELECT count(*) FROM email_log")).scalar() == 1  # alert row dropped, old row kept
            with pytest.raises(IntegrityError):
                c.execute(text(
                    "INSERT INTO email_log (direction, kind, from_addr, to_addr, subject, body_text, status, attempts, created_at) "
                    "VALUES ('outbound','alert','a@x','b@x','s','b','queued',0,'2026-01-01 00:00:00')"
                ))
        eng.dispose()
        eng2.dispose()
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
