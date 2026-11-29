"""Classifier trace, request rules, circuit breaker and triage_logs rows (SPEC 11.4, 11.6). Stub clients only."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.classifier.base import ClassifierError, EmailInput
from app.classifier.keyword import KeywordClassifier
from app.classifier.llm import CircuitBreaker, ClaudeClassifier, FallbackClassifier
from app.classifier.prompt import PROMPT_HASH, PROMPT_VERSION
from app.config import Settings
from app.models import TriageLog
from app.services import intake
from tests.conftest import make_eml
from tests.test_classifier_llm import EMAIL, GOOD, StubClient, tool_response


def response(payload=GOOD, stop_reason="tool_use", blocks=None):
    content = blocks if blocks is not None else [SimpleNamespace(type="tool_use", name="record_classification", input=payload)]
    return SimpleNamespace(
        content=content, stop_reason=stop_reason, usage=SimpleNamespace(input_tokens=321, output_tokens=45),
        _request_id="req_abc",
    )


def test_haiku_forces_tool_choice_others_use_auto():
    for model, expected in (
        ("claude-haiku-5-5", {"type": "tool", "name": "record_classification"}),
        ("claude-sonnet-5-5", {"type": "auto"}),
        ("claude-opus-5-5", {"type": "auto"}),
    ):
        client = StubClient(response())
        ClaudeClassifier(model=model, client=client).classify(EMAIL)
        assert client.calls[0]["tool_choice"] == expected


def test_request_parameters():
    client = StubClient(response())
    ClaudeClassifier(model="claude-sonnet-5-5", client=client, effort="medium").classify(EMAIL)
    kw = client.calls[0]
    assert kw["max_tokens"] == 2000
    assert kw["output_config"] == {"effort": "medium"}
    assert "temperature" not in kw


def test_effort_default_low_and_setting_validated():
    client = StubClient(response())
    ClaudeClassifier(client=client).classify(EMAIL)
    assert client.calls[0]["output_config"] == {"effort": "low"}
    assert Settings().CLASSIFIER_EFFORT == "low"
    with pytest.raises(ValueError):
        Settings(CLASSIFIER_EFFORT="max")


def test_thinking_block_first_is_skipped():
    blocks = [
        SimpleNamespace(type="thinking", thinking="hmm"),
        SimpleNamespace(type="text", text="ok"),
        SimpleNamespace(type="tool_use", name="record_classification", input=GOOD),
    ]
    c = ClaudeClassifier(client=StubClient(response(blocks=blocks))).classify(EMAIL)
    assert c.department == "IT"


def test_trace_fields_on_success():
    c = ClaudeClassifier(model="claude-haiku-5-5", client=StubClient(response())).classify(EMAIL)
    t = c.trace
    assert t["source"] == "llm" and t["parsed_ok"] is True and t["stop_reason"] == "tool_use"
    assert (t["input_tokens"], t["output_tokens"], t["request_id"]) == (321, 45, "req_abc")
    assert t["prompt_version"] == PROMPT_VERSION and t["prompt_hash"] == PROMPT_HASH and len(PROMPT_HASH) == 16
    assert len(t["input_hash"]) == 64 and t["latency_ms"] >= 0
    assert json.loads(t["raw_response"]) == GOOD
    assert c == c.__class__(**{**c.__dict__, "trace": None})  # trace is excluded from equality


def test_refusal_is_classifier_error_with_trace():
    with pytest.raises(ClassifierError) as ei:
        ClaudeClassifier(client=StubClient(response(stop_reason="refusal", blocks=[]))).classify(EMAIL)
    assert ei.value.trace["stop_reason"] == "refusal" and ei.value.trace["parsed_ok"] is False


def test_validation_error_is_scrubbed_of_model_output():
    bad = {**GOOD, "department": "TOP SECRET QUOTE FROM THE EMAIL"}
    with pytest.raises(ClassifierError) as ei:
        ClaudeClassifier(client=StubClient(response(bad))).classify(EMAIL)
    assert "TOP SECRET" not in str(ei.value) and "department" in str(ei.value)
    assert "TOP SECRET" not in (ei.value.trace["error"] or "")


def test_fallback_trace_marks_source_fallback_with_primary_details():
    fb = FallbackClassifier(ClaudeClassifier(model="claude-haiku-5-5", client=StubClient(exc=RuntimeError("down"))),
                            KeywordClassifier(), breaker=False)
    c = fb.classify(EMAIL)
    assert c.source == "keyword" and c.trace["source"] == "fallback"
    assert c.trace["model"] == "claude-haiku-5-5" and "down" in c.trace["error"]


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_breaker_opens_after_three_failures_and_closes_after_five_minutes():
    clock = Clock()
    stub = StubClient(exc=RuntimeError("down"))
    fb = FallbackClassifier(ClaudeClassifier(client=stub), KeywordClassifier(),
                            breaker=CircuitBreaker(clock=clock))
    for _ in range(3):
        fb.classify(EMAIL)
    assert len(stub.calls) == 3
    c = fb.classify(EMAIL)  # open: LLM skipped
    assert len(stub.calls) == 3
    assert c.trace["source"] == "fallback" and c.trace["error"] == "circuit_open"
    clock.t += 299
    fb.classify(EMAIL)
    assert len(stub.calls) == 3
    clock.t += 2  # 5 minutes passed
    fb.classify(EMAIL)
    assert len(stub.calls) == 4  # tried again (fails, so a single failure re-opens it)
    fb.classify(EMAIL)
    assert len(stub.calls) == 4


def test_breaker_resets_on_success_and_can_be_disabled():
    clock = Clock()
    flaky = StubClient(exc=RuntimeError("down"))
    fb = FallbackClassifier(ClaudeClassifier(client=flaky), KeywordClassifier(), breaker=CircuitBreaker(clock=clock))
    fb.classify(EMAIL)
    fb.classify(EMAIL)
    flaky._exc, flaky._response = None, response()
    assert fb.classify(EMAIL).source == "llm"
    flaky._exc = RuntimeError("down")
    fb.classify(EMAIL)
    fb.classify(EMAIL)
    assert len(flaky.calls) == 5  # two more failures after the success: not yet open
    # breaker=False (the eval) never opens
    off = StubClient(exc=RuntimeError("down"))
    fb2 = FallbackClassifier(ClaudeClassifier(client=off), KeywordClassifier(), breaker=False)
    for _ in range(6):
        fb2.classify(EMAIL)
    assert len(off.calls) == 6


# ------------------------------------------------------------------ triage_logs rows
SECRET = "my zebra password is hunter2-unique-token"


def _rows(db):
    db.expire_all()
    return db.scalars(select(TriageLog).order_by(TriageLog.id)).all()


def test_triage_row_for_llm(db):
    clf = ClaudeClassifier(model="claude-haiku-5-5", client=StubClient(response()))
    intake.process_inbound(db, make_eml(msg_id="<a@x>", body=f"vpn network problem {SECRET}"), clf)
    (row,) = _rows(db)
    assert row.source == "llm" and row.model == "claude-haiku-5-5" and row.parsed_ok is True
    assert row.input_tokens == 321 and row.request_id == "req_abc" and row.stop_reason == "tool_use"
    assert row.final_department == "IT" and row.needs_triage is False
    assert json.loads(row.raw_response) == GOOD


def test_triage_row_for_fallback_and_keyword(db):
    fb = FallbackClassifier(ClaudeClassifier(model="claude-haiku-5-5", client=StubClient(exc=RuntimeError("down"))),
                            KeywordClassifier(), breaker=False)
    intake.process_inbound(db, make_eml(msg_id="<b@x>", subject="vpn down", body=f"vpn network problem {SECRET}"), fb)
    intake.process_inbound(db, make_eml(msg_id="<c@x>", subject="vpn down 2", body=f"vpn network problem {SECRET}"),
                           KeywordClassifier())
    fall, kw = _rows(db)
    assert fall.source == "fallback" and fall.model == "claude-haiku-5-5" and fall.parsed_ok is False
    assert "down" in fall.error and fall.raw_response is None
    assert kw.source == "keyword" and kw.model is None and kw.parsed_ok is True and kw.error is None
    assert fall.prompt_version == PROMPT_VERSION and len(kw.prompt_hash) == 16


def test_no_email_text_in_any_triage_column(db):
    clf = ClaudeClassifier(client=StubClient(response()))
    intake.process_inbound(db, make_eml(msg_id="<d@x>", subject="unique-subject-marker", body=f"vpn {SECRET}"), clf)
    (row,) = _rows(db)
    dumped = " ".join(str(getattr(row, c.name)) for c in TriageLog.__table__.columns)
    assert "hunter2" not in dumped and "unique-subject-marker" not in dumped
    assert row.input_chars > 0 and len(row.input_hash) == 64
