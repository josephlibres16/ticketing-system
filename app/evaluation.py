"""Classifier evaluation on a labeled set: accuracy, triage rate, confusion table, threshold sweep.

Pure functions (no DB, no network of their own) so they can be unit-tested with a fake classifier.
"""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from app.classifier.base import Classifier, EmailInput
from app.classifier.keyword import KeywordClassifier
from app.classifier.policy import apply_policy

LABELS = ("IT", "HR", "FIN", "UNCLEAR")
COLUMNS = ("IT", "HR", "FIN", "TRIAGE")
SWEEP = tuple(round(0.50 + 0.05 * i, 2) for i in range(9))  # 0.50 .. 0.90
DEFAULT_FILE = Path(__file__).resolve().parent.parent / "samples" / "eval" / "labeled.jsonl"


@dataclass(frozen=True)
class LabeledEmail:
    subject: str
    body: str
    sender: str
    department: str
    priority: str


def load_labeled(path: Path | str) -> list[LabeledEmail]:
    items: list[LabeledEmail] = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            d = json.loads(line)
            item = LabeledEmail(d["subject"], d["body"], d["sender"], d["department"], d["priority"])
        except (ValueError, KeyError) as exc:
            raise ValueError(f"{path}:{n}: invalid labeled row ({exc})") from exc
        if item.department not in LABELS:
            raise ValueError(f"{path}:{n}: department must be one of {LABELS}")
        items.append(item)
    return items


def _metrics_at(rows: list[tuple[LabeledEmail, object]], threshold: float) -> dict:
    """`rows` = (item, Decision) pairs already computed for this threshold."""
    total = len(rows)
    routed = [(i, d) for i, d in rows if not d.needs_triage]
    routed_correct = sum(1 for i, d in routed if d.department_code == i.department)
    triaged = total - len(routed)
    # triage counts as an abstention: a miss for a labeled department, correct for a labeled UNCLEAR
    overall_correct = routed_correct + sum(1 for i, d in rows if d.needs_triage and i.department == "UNCLEAR")
    prio_correct = sum(1 for i, d in rows if d.priority == i.priority)
    confusion = {lab: Counter() for lab in LABELS}
    for i, d in rows:
        confusion[i.department][d.department_code or "TRIAGE"] += 1
    return {
        "threshold": threshold,
        "total": total,
        "routed": len(routed),
        "routed_correct": routed_correct,
        "routed_accuracy": routed_correct / len(routed) if routed else None,
        "triaged": triaged,
        "triage_rate": triaged / total if total else 0.0,
        "overall_correct": overall_correct,
        "overall_accuracy": overall_correct / total if total else 0.0,
        "priority_correct": prio_correct,
        "priority_accuracy": prio_correct / total if total else 0.0,
        "confusion": {k: dict(v) for k, v in confusion.items()},
    }


def evaluate(
    items: list[LabeledEmail],
    classifier: Classifier,
    threshold: float,
    sweep: tuple[float, ...] = SWEEP,
    keyword: Classifier | None = None,
) -> dict:
    """Classify every item once, then apply the policy at `threshold` and at each sweep value."""
    keyword = keyword or KeywordClassifier()
    classified = []
    sources: Counter = Counter()
    for it in items:
        email = EmailInput(subject=it.subject, body=it.body, sender=it.sender)
        c = classifier.classify(email)
        sources[c.source] += 1
        classified.append((it, c, keyword.classify(email), email))

    def at(th: float) -> dict:
        return _metrics_at([(it, apply_policy(c, kw, email, th)) for it, c, kw, email in classified], th)

    result = at(threshold)
    result["sources"] = dict(sources)
    result["sweep"] = [at(th) for th in sweep]
    return result


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.1f}%"


def format_report(res: dict, backend: str, label_file: str = "") -> str:
    out: list[str] = []
    th = res["threshold"]
    out.append(f"Classifier evaluation: backend={backend}, n={res['total']}, threshold={th:.2f}")
    if label_file:
        out.append(f"File: {label_file}")
    out.append("Sources: " + ", ".join(f"{k}={v}" for k, v in sorted(res["sources"].items())))
    out.append("")
    out.append(f"Routed accuracy (routed tickets only): {_pct(res['routed_accuracy'])}  ({res['routed_correct']}/{res['routed']})")
    out.append(f"Triage rate:                           {_pct(res['triage_rate'])}  ({res['triaged']}/{res['total']})")
    out.append(
        f"Overall accuracy (triage = abstain):   {_pct(res['overall_accuracy'])}  ({res['overall_correct']}/{res['total']})"
        "  [triage is a miss, except for UNCLEAR-labeled emails]"
    )
    out.append(f"Priority accuracy:                     {_pct(res['priority_accuracy'])}  ({res['priority_correct']}/{res['total']})")
    out.append("")
    out.append("Confusion (rows = true label, columns = routed to):")
    out.append("  " + "true".ljust(9) + "".join(c.rjust(8) for c in COLUMNS))
    for lab in LABELS:
        row = res["confusion"].get(lab, {})
        out.append("  " + lab.ljust(9) + "".join(str(row.get(c, 0)).rjust(8) for c in COLUMNS))
    out.append("")
    out.append("Threshold sweep:")
    out.append("  " + "threshold".ljust(11) + "routed acc".rjust(12) + "triage rate".rjust(13) + "overall acc".rjust(13))
    for s in res["sweep"]:
        out.append(
            "  " + f"{s['threshold']:.2f}".ljust(11)
            + _pct(s["routed_accuracy"]).rjust(12)
            + _pct(s["triage_rate"]).rjust(13)
            + _pct(s["overall_accuracy"]).rjust(13)
        )
    return "\n".join(out)
