"""Confidence adjustment, triage threshold and priority policy (SPEC section 5)."""
from __future__ import annotations

from dataclasses import dataclass

from app.classifier.base import Classification, EmailInput
from app.classifier.keyword import HARD_IMPACT, has_clear_winner

PRIORITY_ORDER = ("low", "medium", "high", "urgent")


@dataclass(frozen=True)
class Decision:
    department_code: str | None
    priority: str
    confidence: float
    needs_triage: bool
    triage_reason: str | None


def _bump_to_at_least(priority: str, floor: str) -> str:
    if PRIORITY_ORDER.index(priority) < PRIORITY_ORDER.index(floor):
        return floor
    return priority


def apply_policy(
    c: Classification,
    kw: Classification | None,
    email: EmailInput,
    threshold: float,
) -> Decision:
    reasons: list[str] = []
    conf = c.department_confidence

    # 1. unclear / not a request
    if c.department == "UNCLEAR" or not c.is_request:
        conf = 0.0
        reasons.append("not a request" if not c.is_request else "classifier answered UNCLEAR")

    # 2. thin evidence
    if len(f"{email.subject} {email.body}".strip()) < 25 and conf > 0.50:
        conf = 0.50
        reasons.append("very little text")

    # 3. cross-check against keyword classifier (skipped when c is the keyword classifier)
    if (
        kw is not None
        and c.source != "keyword"
        and has_clear_winner(kw)
        and kw.department != c.department
    ):
        conf *= 0.80
        reasons.append(f"keyword classifier disagrees ({kw.department})")

    # 4. clamp + round
    conf = round(min(1.0, max(0.0, conf)), 2)

    # UNCLEAR / non-requests are never routable, even if the threshold is misconfigured to 0
    needs_triage = conf < threshold or c.department == "UNCLEAR" or not c.is_request
    triage_reason = None
    if needs_triage:
        detail = "; ".join(reasons) if reasons else "low confidence"
        triage_reason = f"Needs triage: confidence {conf:.2f} < {threshold:.2f} ({detail})"

    # priority policy (never causes triage)
    priority = c.priority
    if c.priority_confidence < 0.60:
        priority = "medium"
    if HARD_IMPACT.search(f"{email.subject}\n{email.body}"):
        priority = _bump_to_at_least(priority, "high")
    # Only the LLM's self-reported urgent is doubted. The keyword classifier's urgent is a
    # deterministic rule (hard impact + company-wide) with a constant 0.6 confidence; applying
    # the downgrade to it would make urgent unreachable whenever the keyword path is used.
    if priority == "urgent" and c.source != "keyword" and c.priority_confidence < 0.75:
        priority = "high"

    return Decision(
        department_code=None if needs_triage else c.department,
        priority=priority,
        confidence=conf,
        needs_triage=needs_triage,
        triage_reason=triage_reason,
    )
