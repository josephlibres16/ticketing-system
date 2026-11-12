"""Seeding runs on every Render deploy, so it must refuse weak passwords outside dev."""
import pytest
from sqlalchemy import func, select

from app import cli
from app.config import Settings
from app.models import User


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
    assert again == {"departments": 0, "users": 0}


def test_dev_seed_allows_default_password(monkeypatch, db):
    _use(monkeypatch, APP_ENV="dev")
    cli.seed(db)  # no exception
