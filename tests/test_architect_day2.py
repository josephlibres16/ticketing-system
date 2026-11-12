"""Regression tests for the Day 2 architect review fixes."""
from types import SimpleNamespace

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import select

from app import security
from app.classifier import factory
from app.classifier.base import Classification, ClassifierError, EmailInput
from app.classifier.keyword import KeywordClassifier
from app.classifier.llm import ClaudeClassifier, FallbackClassifier
from app.classifier.policy import apply_policy
from app.config import Settings
from app.models import Ticket, User
from tests.conftest import make_ticket

LONG_BODY = "The whole office has been unable to work since this morning, please help."


def _cls(dept="IT", conf=0.9, priority="medium", pconf=0.9, source="llm", is_request=True):
    return Classification(
        department=dept, department_confidence=conf, priority=priority, priority_confidence=pconf,
        summary="s", reasoning="r", signals=(), is_request=is_request, source=source,
    )


# ---------------------------------------------------------------- CSRF coverage
CSRF_EXEMPT = {"/internal/tick", "/dev/ingest"}  # token-authenticated / dev-only, no session


def _dep_calls(dependant):
    for d in dependant.dependencies:
        yield d.call
        yield from _dep_calls(d)


def test_every_unsafe_route_has_csrf_protect():
    from app.main import app

    missing = [
        f"{sorted(r.methods)} {r.path}"
        for r in app.routes
        if isinstance(r, APIRoute)
        and r.methods - {"GET", "HEAD", "OPTIONS"}
        and r.path not in CSRF_EXEMPT
        and security.csrf_protect not in set(_dep_calls(r.dependant))
    ]
    assert not missing, f"routes without csrf_protect: {missing}"


# ---------------------------------------------------------------- login throttle
def test_throttle_flood_does_not_unlock_target():
    security.reset_login_throttle()
    try:
        for _ in range(security.LOGIN_MAX_FAILURES):
            security.record_login_failure("victim@example.com", now=1.0)
        for i in range(security._MAX_TRACKED_EMAILS + 50):
            security.record_login_failure(f"flood{i}@example.com", now=2.0)
        assert security.login_locked("victim@example.com", now=3.0)
        assert len(security._failures) <= security._MAX_TRACKED_EMAILS
    finally:
        security.reset_login_throttle()


def test_throttle_key_is_normalised():
    security.reset_login_throttle()
    try:
        for _ in range(security.LOGIN_MAX_FAILURES):
            security.record_login_failure("  Victim@Example.com ", now=1.0)
        assert security.login_locked("victim@example.com", now=2.0)
        long = "a" * 300 + "@example.com"
        for _ in range(security.LOGIN_MAX_FAILURES):
            security.record_login_failure(long, now=1.0)
        assert security.login_locked(long, now=2.0)
    finally:
        security.reset_login_throttle()


# ---------------------------------------------------------------- ticket scope
def test_scope_lead_without_department_sees_only_triage_and_unknown_role_nothing(db):
    make_ticket(db, "IT")
    tri = make_ticket(db, "UNCLEAR", confidence=0.1)
    lead = db.scalar(select(User).where(User.email == "it.lead@example.com"))
    agent = db.scalar(select(User).where(User.email == "it.agent1@example.com"))

    def ids(role, dept_id):
        u = SimpleNamespace(role=role, department_id=dept_id)
        return set(db.scalars(select(Ticket.id).where(security.ticket_scope(u))).all())

    assert ids("lead", None) == {tri.id}
    assert ids("agent", None) == set()
    assert ids("guest", agent.department_id) == set()
    assert tri.id in ids("lead", lead.department_id)


# ---------------------------------------------------------------- config / startup
def test_app_env_is_normalised_and_validated():
    assert Settings(_env_file=None, APP_ENV="Production").APP_ENV == "prod"
    assert Settings(_env_file=None, APP_ENV=" DEV ").APP_ENV == "dev"
    with pytest.raises(ValueError):
        Settings(_env_file=None, APP_ENV="staging")


def test_prod_startup_refuses_default_secrets_and_hides_docs(monkeypatch):
    import app.main as main

    def use(**kw):
        s = Settings(_env_file=None, APP_ENV="prod", **kw)
        monkeypatch.setattr(main, "get_settings", lambda: s)

    use(SECRET_KEY="k" * 40, INTERNAL_TICK_TOKEN="change-me")
    with pytest.raises(RuntimeError):
        main.create_app()
    use(SECRET_KEY="change-me", INTERNAL_TICK_TOKEN="t" * 32)
    with pytest.raises(RuntimeError):
        main.create_app()
    use(SECRET_KEY="k" * 40, INTERNAL_TICK_TOKEN="t" * 32)
    prod_app = main.create_app()
    assert prod_app.docs_url is None and prod_app.openapi_url is None
    assert "/dev/ingest" not in {getattr(r, "path", None) for r in prod_app.routes}


# ---------------------------------------------------------------- classifier
def test_factory_falls_back_to_keyword_when_client_cannot_be_built(monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("sdk broken")

    monkeypatch.setattr(factory, "ClaudeClassifier", boom)
    s = Settings(_env_file=None, CLASSIFIER_BACKEND="llm", ANTHROPIC_API_KEY="test-key")
    assert isinstance(factory.get_classifier(s), KeywordClassifier)


class _StubClient:
    def __init__(self, payload):
        self.messages = SimpleNamespace(create=lambda **kw: SimpleNamespace(
            content=[SimpleNamespace(type="tool_use", name="record_classification", input=payload)]
        ))


def _payload(**over):
    p = {
        "is_request": True, "department": "IT", "department_confidence": 0.9, "priority": "high",
        "priority_confidence": 0.8, "summary": "Reset\npassword\r\n  now", "signals": [], "reasoning": "r",
    }
    p.update(over)
    return p


def test_llm_summary_is_single_line_and_integer_confidence_ok():
    c = ClaudeClassifier(client=_StubClient(_payload(department_confidence=1))).classify(
        EmailInput(subject="s", body="b", sender="a@example.com")
    )
    assert c.summary == "Reset password now" and c.department_confidence == 1.0


@pytest.mark.parametrize("bad", [{"department_confidence": "0.9"}, {"priority_confidence": True}])
def test_llm_non_numeric_confidence_falls_back_to_keyword(bad):
    email = EmailInput(subject="password reset", body="I forgot my password", sender="a@example.com")
    llm = ClaudeClassifier(client=_StubClient(_payload(**bad)))
    with pytest.raises(ClassifierError):
        llm.classify(email)
    assert FallbackClassifier(llm, KeywordClassifier()).classify(email).source == "keyword"


# ---------------------------------------------------------------- policy
def test_keyword_urgent_is_not_downgraded_but_llm_urgent_is():
    email = EmailInput(subject="Office update", body=LONG_BODY, sender="a@example.com")
    kw = _cls(priority="urgent", pconf=0.6, source="keyword")
    assert apply_policy(kw, None, email, 0.70).priority == "urgent"
    llm = _cls(priority="urgent", pconf=0.6, source="llm")
    assert apply_policy(llm, None, email, 0.70).priority == "high"


def test_unclear_never_routed_even_with_zero_threshold():
    email = EmailInput(subject="Office update", body=LONG_BODY, sender="a@example.com")
    d = apply_policy(_cls(dept="UNCLEAR", conf=0.9), None, email, 0.0)
    assert d.needs_triage and d.department_code is None
    d = apply_policy(_cls(is_request=False), None, email, 0.0)
    assert d.needs_triage and d.department_code is None
