import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import models  # noqa: E402,F401
from app.cli import seed  # noqa: E402
from app.db import Base  # noqa: E402
from tests.fakes import FakeClassifier, FakeGateway  # noqa: E402

# Cheap argon2 parameters for tests only (hashes embed their params, so verify still works).
from argon2 import PasswordHasher  # noqa: E402

from app import security as _security  # noqa: E402

_security._hasher = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)


@pytest.fixture
def engine():
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def db(engine):
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with Session() as s:
        seed(s)
        yield s


@pytest.fixture
def classifier():
    return FakeClassifier()


@pytest.fixture
def gateway():
    return FakeGateway()


@pytest.fixture(autouse=True)
def _fresh_llm_breaker():
    from app.classifier.llm import DEFAULT_BREAKER

    DEFAULT_BREAKER.reset()
    yield
    DEFAULT_BREAKER.reset()


@pytest.fixture(autouse=True)
def _fresh_login_throttle():
    from app import security

    security.reset_login_throttle()
    yield
    security.reset_login_throttle()


@pytest.fixture
def make_client(engine, db, gateway):
    """Factory: new TestClient (own cookie jar) bound to the test DB and FakeGateway."""
    from fastapi.testclient import TestClient

    from app.db import get_db
    from app.deps import get_mail_gateway
    from app.main import create_app

    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    app = create_app()

    def override_db():
        with Session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_mail_gateway] = lambda: gateway

    def factory() -> TestClient:
        return TestClient(app)

    return factory


def seed_password() -> str:
    from app.config import get_settings

    return get_settings().SEED_DEFAULT_PASSWORD.get_secret_value()


def page_csrf(client, path: str = "/login") -> str:
    import re

    html = client.get(path).text
    return re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)


def login(client, email: str, password: str | None = None):
    token = page_csrf(client, "/login")
    return client.post(
        "/login",
        data={"email": email, "password": password or seed_password(), "csrf_token": token},
        follow_redirects=False,
    )


def make_ticket(db, department="IT", subject="Need help please", msg_id=None, confidence=0.95, priority="medium"):
    """Create a ticket through the real intake pipeline with a fake classifier."""
    import itertools

    from app.services import intake
    from tests.fakes import FakeClassifier, make_classification

    n = next(make_ticket.counter)
    cls = make_classification(department, confidence, priority=priority)
    res = intake.process_inbound(
        db,
        make_eml(subject=subject, msg_id=msg_id or f"<t{n}@example.com>", frm=f"Req {n} <req{n}@example.com>"),
        FakeClassifier(cls),
    )
    assert res.ticket is not None
    return res.ticket


import itertools  # noqa: E402

make_ticket.counter = itertools.count(1)


def make_eml(subject="Hello there", body="Please help with my request today.",
             frm="Alice <alice@example.com>", msg_id="<m1@example.com>", extra_headers=None) -> bytes:
    from email.message import EmailMessage

    m = EmailMessage()
    m["From"] = frm
    m["To"] = "helpdesk@example.com"
    m["Subject"] = subject
    if msg_id:
        m["Message-ID"] = msg_id
    for k, v in (extra_headers or {}).items():
        m[k] = v
    m.set_content(body)
    return m.as_bytes()
