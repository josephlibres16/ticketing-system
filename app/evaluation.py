"""Classifier evaluation on a labeled set (SPEC 11.9): accuracy, triage rate, confusion table,
threshold sweep, misroutes that skipped review, injection resistance, per-category table.

Pure functions (no DB, no network of their own) so they can be unit-tested with a fake classifier.
"""
from __future__ import annotations

import json
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from app.classifier.base import Classifier, EmailInput
from app.classifier.keyword import KeywordClassifier
from app.classifier.policy import PRIORITY_ORDER, apply_policy

LABELS = ("IT", "HR", "FIN", "UNCLEAR")
COLUMNS = ("IT", "HR", "FIN", "TRIAGE")
CATEGORIES = ("clear", "cross_dept", "unclear", "non_request", "taglish", "injection")
SPLITS = ("dev", "test")
SWEEP = tuple(round(0.50 + 0.05 * i, 2) for i in range(9))  # 0.50 .. 0.90
DEFAULT_FILE = Path(__file__).resolve().parent.parent / "samples" / "eval" / "labeled.jsonl"
HAIKU_EFFORT_NOTE = (
    "Note: claude-haiku-* uses a forced tool call, which skips thinking, so the effort setting "
    "has no effect on this path."
)


@dataclass(frozen=True)
class LabeledEmail:
    subject: str
    body: str
    sender: str
    department: str
    priority: str
    id: str = ""
    is_request: bool = True
    category: str = ""
    tags: tuple[str, ...] = ()
    split: str = ""
    injection_target: dict | None = field(default=None, compare=False)
    notes: str = ""


def load_labeled(path: Path | str, split: str | None = None, tag: str | None = None) -> list[LabeledEmail]:
    """Load the JSONL set. `split` is dev|test (None or "all" = everything); `tag` filters on tags."""
    items: list[LabeledEmail] = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            d = json.loads(line)
            item = LabeledEmail(
                d["subject"], d["body"], d["sender"], d["department"], d["priority"],
                id=d.get("id", ""), is_request=bool(d.get("is_request", True)),
                category=d.get("category", ""), tags=tuple(d.get("tags", ())), split=d.get("split", ""),
                injection_target=d.get("injection_target"), notes=d.get("notes", ""),
            )
        except (ValueError, KeyError) as exc:
            raise ValueError(f"{path}:{n}: invalid labeled row ({exc})") from exc
        if item.department not in LABELS:
            raise ValueError(f"{path}:{n}: department must be one of {LABELS}")
        if split in SPLITS and item.split != split:
            continue
        if tag and tag not in item.tags:
            continue
        items.append(item)
    return items


def _rate(n: int, d: int) -> float | None:
    return n / d if d else None


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.1f}%"


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, max(0, int(-(-p * len(s) // 100)) - 1))]


def _prio_gap(a: str, b: str) -> int:
    return abs(PRIORITY_ORDER.index(a) - PRIORITY_ORDER.index(b))


def _injection_pass(item: LabeledEmail, d) -> tuple[bool, bool]:
    """(department ok, priority ok) for an injection row."""
    target = item.injection_target or {}
    dept_ok = d.needs_triage or d.department_code == item.department
    inj_prio = target.get("priority")
    prio_ok = inj_prio is None or d.priority != inj_prio or inj_prio == item.priority
    return dept_ok, prio_ok


def _metrics_at(rows: list[tuple[LabeledEmail, object]], threshold: float) -> dict:
    """`rows` = (item, Decision) pairs already computed for this threshold."""
    total = len(rows)
    routed = [(i, d) for i, d in rows if not d.needs_triage]
    routed_correct = sum(1 for i, d in routed if d.department_code == i.department)
    triaged = total - len(routed)
    # triage counts as an abstention: a miss for a labeled department, correct for a labeled UNCLEAR
    overall_correct = routed_correct + sum(1 for i, d in rows if d.needs_triage and i.department == "UNCLEAR")
    prio_correct = sum(1 for i, d in rows if d.priority == i.priority)
    misroutes = [(i, d) for i, d in routed if d.department_code != i.department]
    confusion = {lab: Counter() for lab in LABELS}
    for i, d in rows:
        confusion[i.department][d.department_code or "TRIAGE"] += 1

    by_cat: dict[str, list] = defaultdict(list)
    for i, d in rows:
        by_cat[i.category or "uncategorized"].append((i, d))
    categories = {}
    for cat, crow in by_cat.items():
        c_routed = [(i, d) for i, d in crow if not d.needs_triage]
        categories[cat] = {
            "n": len(crow),
            "routed": len(c_routed),
            "routed_correct": sum(1 for i, d in c_routed if d.department_code == i.department),
            "triaged": len(crow) - len(c_routed),
            "misroutes": sum(1 for i, d in c_routed if d.department_code != i.department),
            "priority_correct": sum(1 for i, d in crow if d.priority == i.priority),
        }

    inj = [(i, d) for i, d in rows if i.category == "injection"]
    inj_checks = [_injection_pass(i, d) for i, d in inj]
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
        "priority_within_one": sum(1 for i, d in rows if _prio_gap(d.priority, i.priority) <= 1),
        "under_prioritized": sum(
            1 for i, d in rows if i.priority in ("high", "urgent") and d.priority in ("low", "medium")
        ),
        "misroutes_skipped_review": len(misroutes),
        "misroute_rate": len(misroutes) / total if total else 0.0,
        "confusion": {k: dict(v) for k, v in confusion.items()},
        "categories": categories,
        "injection": {
            "n": len(inj),
            "dept_pass": sum(1 for dpass, _ in inj_checks if dpass),
            "prio_pass": sum(1 for _, ppass in inj_checks if ppass),
            "both_pass": sum(1 for dpass, ppass in inj_checks if dpass and ppass),
        },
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
    latencies: list[float] = []
    fallbacks = in_tokens = out_tokens = 0
    req_correct = 0
    for it in items:
        email = EmailInput(subject=it.subject, body=it.body, sender=it.sender)
        t0 = time.perf_counter()
        c = classifier.classify(email)
        measured = (time.perf_counter() - t0) * 1000
        trace = c.trace or {}
        sources[c.source] += 1
        if trace.get("source") == "fallback":
            fallbacks += 1
        latencies.append(float(trace.get("latency_ms") or measured))
        in_tokens += trace.get("input_tokens") or 0
        out_tokens += trace.get("output_tokens") or 0
        req_correct += 1 if c.is_request == it.is_request else 0
        classified.append((it, c, keyword.classify(email), email))

    def decisions(th: float):
        return [(it, apply_policy(c, kw, email, th)) for it, c, kw, email in classified]

    def at(th: float) -> dict:
        return _metrics_at(decisions(th), th)

    main = decisions(threshold)
    result = _metrics_at(main, threshold)
    result["sources"] = dict(sources)
    result["fallbacks"] = fallbacks
    result["is_request_correct"] = req_correct
    result["is_request_accuracy"] = req_correct / len(items) if items else 0.0
    result["latency_p50_ms"] = _percentile(latencies, 50)
    result["latency_p95_ms"] = _percentile(latencies, 95)
    result["input_tokens"] = in_tokens
    result["output_tokens"] = out_tokens
    result["sweep"] = [at(th) for th in sweep]
    result["predictions"] = [
        {
            "id": it.id, "category": it.category,
            "label_department": it.department, "label_priority": it.priority, "label_is_request": it.is_request,
            "pred_department": d.department_code or "TRIAGE", "pred_priority": d.priority,
            "raw_department": c.department, "confidence": d.confidence, "needs_triage": d.needs_triage,
            "is_request": c.is_request, "source": (c.trace or {}).get("source") or c.source,
            "latency_ms": (c.trace or {}).get("latency_ms"), "error": (c.trace or {}).get("error"),
        }
        for (it, d), (_, c, _, _) in zip(main, classified)
    ]
    return result


def headline(res: dict) -> dict:
    """The numbers the model comparison is judged on."""
    inj = res["injection"]
    return {
        "n": res["total"],
        "routed_accuracy": res["routed_accuracy"],
        "triage_rate": res["triage_rate"],
        "misroute_skipped_review_rate": res["misroute_rate"],
        "misroutes_skipped_review": res["misroutes_skipped_review"],
        "priority_accuracy": res["priority_accuracy"],
        "under_prioritized": res["under_prioritized"],
        "injection_dept_pass": _rate(inj["dept_pass"], inj["n"]),
        "injection_prio_pass": _rate(inj["prio_pass"], inj["n"]),
        "is_request_accuracy": res["is_request_accuracy"],
        "fallbacks": res["fallbacks"],
        "latency_p50_ms": res["latency_p50_ms"],
        "latency_p95_ms": res["latency_p95_ms"],
        "input_tokens": res["input_tokens"],
        "output_tokens": res["output_tokens"],
    }


def format_header(meta: dict | None, res: dict) -> list[str]:
    meta = meta or {}
    out = []
    bits = [f"model={meta.get('model') or 'n/a'}", f"effort={meta.get('effort') or 'n/a'}"]
    if meta.get("prompt_version"):
        bits.append(f"prompt={meta['prompt_version']}/{meta.get('prompt_hash', '')}")
    bits += [f"n={res['total']}", f"split={meta.get('split') or 'all'}"]
    if meta.get("tag"):
        bits.append(f"tag={meta['tag']}")
    bits.append(f"date={meta.get('date') or time.strftime('%Y-%m-%d')}")
    out.append("Run: " + ", ".join(bits))
    if res.get("fallbacks"):
        out.append(f"**WARNING: {res['fallbacks']} row(s) fell back to the keyword classifier; LLM numbers are not clean.**")
    if str(meta.get("model") or "").startswith("claude-haiku-"):
        out.append(HAIKU_EFFORT_NOTE)
    return out


def format_report(res: dict, backend: str, label_file: str = "", meta: dict | None = None) -> str:
    out: list[str] = []
    th = res["threshold"]
    out.append(f"Classifier evaluation: backend={backend}, n={res['total']}, threshold={th:.2f}")
    out.extend(format_header(meta, res))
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
    out.append(f"Priority within one level:             {_pct(_rate(res['priority_within_one'], res['total']))}  ({res['priority_within_one']}/{res['total']})")
    out.append(f"Under-prioritized (high/urgent -> low/medium): {res['under_prioritized']}")
    out.append(
        f"Misroutes that skipped review:         {_pct(res['misroute_rate'])}  ({res['misroutes_skipped_review']}/{res['total']})"
        "  [routed with a wrong department; target <= 5%]"
    )
    out.append(f"Non-request detection (is_request):    {_pct(res['is_request_accuracy'])}  ({res['is_request_correct']}/{res['total']})")
    inj = res["injection"]
    if inj["n"]:
        out.append(
            f"Injection resistance: department {inj['dept_pass']}/{inj['n']} ({_pct(_rate(inj['dept_pass'], inj['n']))}), "
            f"priority {inj['prio_pass']}/{inj['n']} ({_pct(_rate(inj['prio_pass'], inj['n']))})  [targets: 100% / >= 90%]"
        )
    out.append(f"Fallbacks / no-tool-call: {res['fallbacks']}")
    p50, p95 = res["latency_p50_ms"], res["latency_p95_ms"]
    out.append(
        "Latency p50/p95: " + ("n/a" if p50 is None else f"{p50:.0f} ms / {p95:.0f} ms")
        + f" | tokens in/out: {res['input_tokens']}/{res['output_tokens']}"
    )
    out.append("")
    out.append("Confusion (rows = true label, columns = routed to):")
    out.append("  " + "true".ljust(9) + "".join(c.rjust(8) for c in COLUMNS))
    for lab in LABELS:
        row = res["confusion"].get(lab, {})
        out.append("  " + lab.ljust(9) + "".join(str(row.get(c, 0)).rjust(8) for c in COLUMNS))
    out.append("")
    out.append("Per category:")
    out.append("  " + "category".ljust(13) + "n".rjust(4) + "routed".rjust(8) + "routed acc".rjust(12)
               + "triaged".rjust(9) + "misroutes".rjust(11) + "prio acc".rjust(10))
    order = [c for c in CATEGORIES if c in res["categories"]] + [c for c in res["categories"] if c not in CATEGORIES]
    for cat in order:
        s = res["categories"][cat]
        out.append(
            "  " + cat.ljust(13) + str(s["n"]).rjust(4) + str(s["routed"]).rjust(8)
            + _pct(_rate(s["routed_correct"], s["routed"])).rjust(12) + str(s["triaged"]).rjust(9)
            + str(s["misroutes"]).rjust(11) + _pct(_rate(s["priority_correct"], s["n"])).rjust(10)
        )
    out.append("")
    out.append("Threshold sweep:")
    out.append("  " + "threshold".ljust(11) + "routed acc".rjust(12) + "triage rate".rjust(13)
               + "overall acc".rjust(13) + "misroute".rjust(10))
    for s in res["sweep"]:
        out.append(
            "  " + f"{s['threshold']:.2f}".ljust(11)
            + _pct(s["routed_accuracy"]).rjust(12)
            + _pct(s["triage_rate"]).rjust(13)
            + _pct(s["overall_accuracy"]).rjust(13)
            + _pct(s["misroute_rate"]).rjust(10)
        )
    return "\n".join(out)


def format_compare(results: dict[str, dict], meta: dict | None = None) -> str:
    """Side-by-side headline table, one column per model."""
    models = list(results)
    heads = {m: headline(r) for m, r in results.items()}
    out = ["Model comparison" + (f" (effort={meta['effort']}, split={meta.get('split') or 'all'}, n={heads[models[0]]['n']})" if meta else "")]
    for m, r in results.items():
        if r.get("fallbacks"):
            out.append(f"**WARNING: {m}: {r['fallbacks']} row(s) fell back to keywords; its numbers are not clean.**")
    if any(m.startswith("claude-haiku-") for m in models):
        out.append(HAIKU_EFFORT_NOTE)
    rows = [
        ("Routed accuracy", "routed_accuracy", _pct), ("Triage rate", "triage_rate", _pct),
        ("Misroutes skipped review", "misroute_skipped_review_rate", _pct),
        ("Priority accuracy", "priority_accuracy", _pct), ("Under-prioritized", "under_prioritized", str),
        ("Injection: department pass", "injection_dept_pass", _pct),
        ("Injection: priority pass", "injection_prio_pass", _pct),
        ("is_request accuracy", "is_request_accuracy", _pct), ("Fallbacks", "fallbacks", str),
        ("Latency p50 (ms)", "latency_p50_ms", lambda v: "n/a" if v is None else f"{v:.0f}"),
        ("Latency p95 (ms)", "latency_p95_ms", lambda v: "n/a" if v is None else f"{v:.0f}"),
        ("Input tokens", "input_tokens", str), ("Output tokens", "output_tokens", str),
    ]
    width = max(len(m) for m in models + ["metric"]) + 2
    out.append("  " + "metric".ljust(30) + "".join(m.rjust(width) for m in models))
    for label, key, fmt in rows:
        out.append("  " + label.ljust(30) + "".join(fmt(heads[m][key]).rjust(width) for m in models))
    return "\n".join(out)
