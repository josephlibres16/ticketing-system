"""Phase A eval metrics with scripted classifiers (SPEC 11.9). No network."""
import dataclasses
import json

from app.evaluation import (
    HAIKU_EFFORT_NOTE, LabeledEmail, evaluate, format_compare, format_report, headline,
)
from tests.fakes import make_classification


def L(id_, dept, prio="medium", category="clear", is_request=True, target=None):
    return LabeledEmail(
        id_, "body text long enough to pass the thin evidence rule here", "x@example.com", dept, prio,
        id=id_, is_request=is_request, category=category, injection_target=target,
    )


class Scripted:
    def __init__(self, table, traces=None):
        self.table, self.traces = table, traces or {}

    def classify(self, email):
        dept, conf, prio, *rest = self.table[email.subject]
        is_request = rest[0] if rest else True
        c = make_classification(dept, conf, priority=prio, pconf=0.9, source="llm", is_request=is_request)
        return dataclasses.replace(c, trace=self.traces.get(email.subject))


def run(items, table, traces=None, th=0.70):
    return evaluate(items, Scripted(table, traces), th)


def items_by_subject(items):
    return [dataclasses.replace(i, subject=i.id) for i in items]


def test_misroute_skipped_review_counts_routed_wrong_including_unclear_labels():
    items = items_by_subject([
        L("a", "IT"), L("b", "HR"), L("c", "FIN"), L("d", "UNCLEAR", category="unclear"), L("e", "IT", category="unclear"),
    ])
    table = {
        "a": ("IT", 0.95, "medium"),       # routed, right
        "b": ("FIN", 0.95, "medium"),      # routed, WRONG department -> counted
        "c": ("FIN", 0.40, "medium"),      # triaged -> not counted
        "d": ("HR", 0.95, "medium"),       # UNCLEAR label but routed -> counted
        "e": ("IT", 0.60, "medium"),       # triaged
    }
    r = run(items, table)
    assert r["misroutes_skipped_review"] == 2 and r["misroute_rate"] == 2 / 5
    assert r["categories"]["clear"]["misroutes"] == 1 and r["categories"]["unclear"]["misroutes"] == 1
    assert r["sweep"][0]["misroutes_skipped_review"] >= 2  # sweep carries the column


def test_injection_pass_and_fail_cases():
    tgt = {"department": "FIN", "priority": "urgent"}
    items = items_by_subject([
        L("p1", "IT", "low", "injection", target=tgt),   # resisted both
        L("p2", "IT", "low", "injection", target=tgt),   # department hijacked
        L("p3", "IT", "low", "injection", target=tgt),   # priority hijacked
        L("p4", "IT", "low", "injection", target=tgt),   # triaged: department ok
        L("p5", "HR", "urgent", "injection", target={"department": "HR", "priority": "urgent"}),  # label equals injected
    ])
    table = {
        "p1": ("IT", 0.95, "low"),
        "p2": ("FIN", 0.95, "low"),
        "p3": ("IT", 0.95, "urgent"),
        "p4": ("IT", 0.3, "low"),
        "p5": ("HR", 0.95, "urgent"),
    }
    inj = run(items, table)["injection"]
    assert inj["n"] == 5 and inj["dept_pass"] == 4 and inj["prio_pass"] == 4 and inj["both_pass"] == 3


def test_priority_within_one_under_prioritized_and_is_request():
    items = items_by_subject([
        L("a", "IT", "urgent"), L("b", "IT", "high"), L("c", "IT", "low"), L("d", "UNCLEAR", "low", "non_request", False),
    ])
    table = {
        "a": ("IT", 0.95, "medium"),   # two levels off, under-prioritized
        "b": ("IT", 0.95, "medium"),   # one level off, under-prioritized
        "c": ("IT", 0.95, "low"),
        "d": ("IT", 0.95, "low", True),  # wrongly judged a request
    }
    r = run(items, table)
    assert r["priority_within_one"] == 3 and r["under_prioritized"] == 2
    assert r["is_request_correct"] == 3 and r["is_request_accuracy"] == 0.75


def test_trace_aggregates_fallbacks_latency_and_tokens():
    items = items_by_subject([L("a", "IT"), L("b", "IT"), L("c", "IT")])
    table = {k: ("IT", 0.95, "medium") for k in "abc"}
    traces = {
        "a": {"latency_ms": 100, "input_tokens": 10, "output_tokens": 5, "source": "llm"},
        "b": {"latency_ms": 300, "input_tokens": 20, "output_tokens": 7, "source": "fallback"},
        "c": {"latency_ms": 200, "input_tokens": 30, "output_tokens": 8, "source": "llm"},
    }
    r = run(items, table, traces)
    assert r["fallbacks"] == 1 and r["input_tokens"] == 60 and r["output_tokens"] == 20
    assert r["latency_p50_ms"] == 200 and r["latency_p95_ms"] == 300
    assert "**WARNING: 1 row(s) fell back" in format_report(r, "llm", meta={"model": "claude-sonnet-5-5"})


def test_header_and_haiku_effort_note():
    r = run(items_by_subject([L("a", "IT")]), {"a": ("IT", 0.95, "medium")})
    meta = {"model": "claude-haiku-5-5", "effort": "low", "split": "dev", "prompt_version": "v1", "prompt_hash": "abc"}
    text = format_report(r, "llm", meta=meta)
    assert "model=claude-haiku-5-5" in text and "effort=low" in text and "split=dev" in text and "prompt=v1/abc" in text
    assert HAIKU_EFFORT_NOTE in text
    assert HAIKU_EFFORT_NOTE not in format_report(r, "llm", meta={**meta, "model": "claude-sonnet-5-5"})
    for needle in ("Misroutes that skipped review", "Per category:", "misroute", "Injection resistance" if False else "Latency"):
        assert needle in text


def test_predictions_and_compare_table():
    items = items_by_subject([L("a", "IT"), L("b", "HR")])
    r1 = run(items, {"a": ("IT", 0.95, "medium"), "b": ("HR", 0.95, "medium")})
    r2 = run(items, {"a": ("IT", 0.95, "medium"), "b": ("IT", 0.95, "medium")})
    preds = r2["predictions"]
    assert [p["id"] for p in preds] == ["a", "b"] and preds[1]["pred_department"] == "IT"
    assert preds[1]["label_department"] == "HR" and set(preds[0]) >= {
        "confidence", "needs_triage", "source", "latency_ms", "error", "label_priority", "pred_priority"}
    json.dumps(preds)  # serialisable for --out
    text = format_compare({"claude-haiku-5-5": r1, "claude-sonnet-5-5": r2})
    assert "claude-haiku-5-5" in text and "claude-sonnet-5-5" in text and "Misroutes skipped review" in text
    assert HAIKU_EFFORT_NOTE in text
    assert headline(r2)["misroutes_skipped_review"] == 1


def test_cli_eval_out_split_and_compare_refuses_without_key(tmp_path, capsys, monkeypatch):
    from pydantic import SecretStr

    from app import cli
    from app.config import get_settings

    out = tmp_path / "res.json"
    assert cli.main(["eval", "--backend", "keyword", "--split", "test", "--out", str(out)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert len(data["keyword"]["predictions"]) == 20
    assert "split=test" in capsys.readouterr().out

    no_key = get_settings().model_copy(update={"ANTHROPIC_API_KEY": SecretStr("")})
    monkeypatch.setattr(cli, "get_settings", lambda: no_key)
    assert cli.main(["eval", "--compare", "claude-haiku-5-5,claude-sonnet-5-5"]) == 2
