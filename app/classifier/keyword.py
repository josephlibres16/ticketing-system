"""Deterministic keyword classifier (offline fallback)."""
from __future__ import annotations

import re

from app.classifier.base import Classification, EmailInput

KEYWORDS: dict[str, tuple[str, ...]] = {
    "IT": (
        "password", "login", "log in", "account", "vpn", "wifi", "wi-fi", "network", "laptop",
        "printer", "software", "install", "email access", "outlook", "access", "permission",
        "server", "monitor", "keyboard", "phishing", "virus", "malware", "license", "reset", "error",
    ),
    "HR": (
        "leave", "vacation", "sick", "benefits", "payslip", "onboarding", "offboarding",
        "resignation", "certificate of employment", "coe", "policy", "attendance", "overtime",
        "maternity", "hmo", "harassment", "grievance", "recruitment", "hiring", "contract",
        "performance review",
    ),
    "FIN": (
        "reimbursement", "reimburse", "invoice", "expense", "purchase order", "po", "budget",
        "payment", "vendor", "receipt", "payroll", "salary", "tax", "2316", "cash advance",
        "refund", "billing", "liquidation", "quotation",
    ),
}

HARD_IMPACT = re.compile(
    r"outage|system down|cannot log ?in|locked out|data breach|phishing|ransomware|"
    r"salary not (received|paid)|payroll not",
    re.IGNORECASE,
)
_WIDE = re.compile(r"\b(everyone|all users|whole team|company-wide)\b", re.IGNORECASE)
_HIGH = re.compile(r"\b(today|by eod|tomorrow|deadline)\b", re.IGNORECASE)
_LOW = re.compile(r"\b(question|wondering|how do i|when convenient|no rush)\b", re.IGNORECASE)


def _compile(term: str) -> re.Pattern:
    # word boundaries on both sides; allow a simple plural suffix
    return re.compile(r"(?<![\w-])" + re.escape(term) + r"(?:s|es)?(?![\w-])", re.IGNORECASE)


_PATTERNS = {dept: [(t, _compile(t)) for t in terms] for dept, terms in KEYWORDS.items()}


def score_departments(subject: str, body: str) -> tuple[dict[str, int], dict[str, list[str]]]:
    scores = {d: 0 for d in KEYWORDS}
    matched: dict[str, list[str]] = {d: [] for d in KEYWORDS}
    for dept, pats in _PATTERNS.items():
        for term, pat in pats:
            pts = 0
            if pat.search(subject):
                pts += 2
            if pat.search(body):
                pts += 1
            if pts:
                scores[dept] += pts
                matched[dept].append(term)
    return scores, matched


def keyword_priority(text: str) -> str:
    hard = bool(HARD_IMPACT.search(text))
    if hard and _WIDE.search(text):
        return "urgent"
    if hard or _HIGH.search(text):
        return "high"
    if _LOW.search(text):
        return "low"
    return "medium"


class KeywordClassifier:
    def classify(self, email: EmailInput) -> Classification:
        scores, matched = score_departments(email.subject, email.body)
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        (top_dept, top), (_, second) = ranked[0], ranked[1]

        if top == 0:
            dept, conf = "UNCLEAR", 0.0
        elif top == second:
            dept, conf = "UNCLEAR", 0.40
        else:
            dept = top_dept
            conf = min(0.85, 0.45 + 0.10 * top + 0.15 * (top - second) / top)

        terms = matched[top_dept] if top else []
        priority = keyword_priority(f"{email.subject}\n{email.body}")
        return Classification(
            department=dept,
            department_confidence=round(conf, 4),
            priority=priority,
            priority_confidence=0.6,
            summary=(email.subject or email.body[:120])[:120],
            reasoning="Keyword match: " + (", ".join(terms) if terms else "none"),
            signals=tuple(terms[:5]),
            is_request=True,
            source="keyword",
            model=None,
            raw={"scores": scores},
        )


def has_clear_winner(c: Classification) -> bool:
    """Cross-check helper: >= 2 keyword hits and strictly ahead of the runner-up."""
    scores = (c.raw or {}).get("scores")
    if not scores or c.department == "UNCLEAR":
        return False
    ranked = sorted(scores.values(), reverse=True)
    return ranked[0] >= 2 and ranked[0] > ranked[1]
