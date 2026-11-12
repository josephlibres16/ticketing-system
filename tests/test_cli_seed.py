"""Seeding runs on every Render deploy, so it must refuse weak passwords outside dev."""
import pytest
from sqlalchemy import func, select

from app import cli
from app.config import Settings
from app.models import User
from app.security import hash_password, verify_password


def _use(monkeypatch, **kw):
    s = Settings(_env_file=None, **kw)
    monkeypatch.setattr(cli, "get_settings", lambda: s)


@pytest.mark.parametrize("pw", [None, "change-me", "short-pw"])
def test_prod_seed_refuses_default_or_short_password(monkeypatch, db, pw):
    kw = {"APP_ENV": "prod"}
    if pw is not None:
        kw["SEED_DEFAULT_PASSWORD"] = pw
    _use(monkeypatch, **kw)
    before = db.scalar(select(func.count(User.id)))
    with pytest.raises(cli.SeedConfigError):
        cli.seed(db)
    assert db.scalar(select(func.count(User.id))) == before


def test_prod_seed_with_strong_password_is_idempotent(monkeypatch, db):
    _use(monkeypatch, APP_ENV="prod", SEED_DEFAULT_PASSWORD="a-long-demo-password")
    cli.seed(db)
    again = cli.seed(db)
    assert again == {"departments": 0, "users": 0, "passwords_reset": 0}


def test_dev_seed_allows_default_password(monkeypatch, db):
    _use(monkeypatch, APP_ENV="dev")
    cli.seed(db)  # no exception


def _hash(db, email):
    return db.scalar(select(User.password_hash).where(User.email == email))


def test_seed_keeps_existing_passwords_without_reset(monkeypatch, db):
    _use(monkeypatch, APP_ENV="prod", SEED_DEFAULT_PASSWORD="first-demo-password")
    cli.seed(db)
    before = _hash(db, "it.agent1@example.com")
    _use(monkeypatch, APP_ENV="prod", SEED_DEFAULT_PASSWORD="second-demo-password")
    c = cli.seed(db)
    assert c["passwords_reset"] == 0
    assert _hash(db, "it.agent1@example.com") == before


def test_seed_reset_updates_demo_accounts_only(monkeypatch, db):
    _use(monkeypatch, APP_ENV="prod", SEED_DEFAULT_PASSWORD="first-demo-password")
    cli.seed(db)
    other = User(email="real.person@example.org", name="Real", role="agent",
                 password_hash=hash_password("their-own-password"), is_active=True)
    db.add(other)
    db.commit()

    _use(monkeypatch, APP_ENV="prod", SEED_DEFAULT_PASSWORD="second-demo-password",
         SEED_RESET_PASSWORDS=True)
    c = cli.seed(db)

    assert c["passwords_reset"] == 10
    for email in ("admin@example.com", "it.agent1@example.com", "fin.lead@example.com"):
        assert verify_password("second-demo-password", _hash(db, email))
    assert verify_password("their-own-password", _hash(db, "real.person@example.org"))


def test_seed_reset_still_refuses_weak_password_in_prod(monkeypatch, db):
    _use(monkeypatch, APP_ENV="prod", SEED_DEFAULT_PASSWORD="weak", SEED_RESET_PASSWORDS=True)
    with pytest.raises(cli.SeedConfigError):
        cli.seed(db)
