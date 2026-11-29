import json

from app import evaluation
from app.evaluation import LabeledEmail, evaluate, format_report, load_labeled
from tests.fakes import make_classification


class ScriptedClassifier:
    """Returns a preset Classification per subject."""

    def __init__(self, table):
        self.table = table

    def classify(self, email):
        dept, conf, prio = self.table[email.subject]
        return make_classification(dept, conf, priority=prio, pconf=0.9, source="llm")


ITEMS = [
    LabeledEmail("a", "some request text that is long enough here", "x@y.z", "IT", "high"),
    LabeledEmail("b", "some request text that is long enough here", "x@y.z", "HR", "low"),
    LabeledEmail("c", "some request text that is long enough here", "x@y.z", "FIN", "medium"),
    LabeledEmail("d", "some request text that is long enough here", "x@y.z", "UNCLEAR", "medium"),
    LabeledEmail("e", "some request text that is long enough here", "x@y.z", "IT", "medium"),
]
TABLE = {
    "a": ("IT", 0.95, "high"),       # routed, correct, priority correct
    "b": ("FIN", 0.90, "low"),       # routed, WRONG dept, priority correct
    "c": ("FIN", 0.60, "medium"),    # triage at 0.70 (abstain, a miss), routed at 0.60
    "d": ("UNCLEAR", 0.40, "high"),  # triage (correct abstain), priority wrong
    "e": ("IT", 0.75, "medium"),     # routed at 0.70/0.75, correct
}


def run(th=0.70):
    return evaluate(ITEMS, ScriptedClassifier(TABLE), th)


def test_metrics_at_default_threshold():
    r = run()
    assert r["total"] == 5 and r["routed"] == 3 and r["routed_correct"] == 2
    assert r["routed_accuracy"] == 2 / 3
    assert r["triaged"] == 2 and r["triage_rate"] == 0.4
    assert r["overall_correct"] == 3 and r["overall_accuracy"] == 0.6  # a, e, and d (UNCLEAR triaged)
    assert r["priority_correct"] == 4 and r["priority_accuracy"] == 0.8
    assert r["sources"] == {"llm": 5}
    assert r["confusion"]["IT"] == {"IT": 2}
    assert r["confusion"]["HR"] == {"FIN": 1}
    assert r["confusion"]["FIN"] == {"TRIAGE": 1}
    assert r["confusion"]["UNCLEAR"] == {"TRIAGE": 1}


def test_sweep_values_and_monotonic_triage():
    r = run()
    assert [s["threshold"] for s in r["sweep"]] == [0.5, 0.55, 0.6, 0.65, 0.7, 0.75, 0.8, 0.85, 0.9]
    rates = [s["triage_rate"] for s in r["sweep"]]
    assert rates == sorted(rates)
    by = {s["threshold"]: s for s in r["sweep"]}
    assert by[0.6]["triaged"] == 1 and by[0.6]["routed"] == 4  # c routed at 0.60 (wrong-free: FIN correct)
    assert by[0.9]["routed"] == 2  # only a and b stay routed at 0.90
    assert by[0.9]["routed_accuracy"] == 0.5


def test_all_triaged_gives_none_accuracy():
    r = evaluate(ITEMS, ScriptedClassifier(TABLE), 0.99, sweep=(0.99,))
    assert r["routed"] == 0 and r["routed_accuracy"] is None and r["triage_rate"] == 1.0
    assert "n/a" in format_report(r, "fake")


def test_report_contains_sections():
    text = format_report(run(), "fake", "f.jsonl")
    for needle in ("Routed accuracy", "Triage rate", "Overall accuracy", "Priority accuracy",
                   "Confusion", "Threshold sweep", "0.50", "0.90"):
        assert needle in text


def test_load_labeled_and_shipped_file(tmp_path):
    items = load_labeled(evaluation.DEFAULT_FILE)
    assert len(items) == 80
    assert len(load_labeled(evaluation.DEFAULT_FILE, tag="v1")) == 30
    assert {i.department for i in items} <= {"IT", "HR", "FIN", "UNCLEAR"}
    assert {i.priority for i in items} <= {"low", "medium", "high", "urgent"}
    p = tmp_path / "bad.jsonl"
    p.write_text(json.dumps({"subject": "s", "body": "b", "sender": "x", "department": "LEGAL", "priority": "low"}))
    try:
        load_labeled(p)
    except ValueError as exc:
        assert "department" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_cli_eval_keyword(capsys):
    from app.cli import main

    assert main(["eval", "--backend", "keyword"]) == 0
    out = capsys.readouterr().out
    assert "backend=keyword" in out and "Threshold sweep" in out


def test_cli_eval_llm_without_key_refuses(capsys, monkeypatch):
    from app import cli
    from pydantic import SecretStr

    from app.config import get_settings

    no_key = get_settings().model_copy(update={"ANTHROPIC_API_KEY": SecretStr("")})
    monkeypatch.setattr(cli, "get_settings", lambda: no_key)
    assert cli.main(["eval", "--backend", "llm"]) == 2
