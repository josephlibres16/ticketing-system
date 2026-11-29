from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class EmailInput:
    subject: str
    body: str
    sender: str
    attachment_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class Classification:
    department: str  # "IT" | "HR" | "FIN" | "UNCLEAR"
    department_confidence: float  # raw, 0..1
    priority: str  # "low" | "medium" | "high" | "urgent"
    priority_confidence: float
    summary: str
    reasoning: str
    signals: tuple[str, ...]
    is_request: bool
    source: str  # "llm" | "keyword"
    model: str | None = None
    raw: dict | None = None
    # per-call diagnostics for triage_logs (latency, tokens, hashes); never part of equality
    trace: dict | None = field(default=None, compare=False)


class Classifier(Protocol):
    def classify(self, email: EmailInput) -> Classification: ...


class ClassifierError(Exception):
    """Raised when a classifier cannot produce a valid result."""

    def __init__(self, message: str = "", trace: dict | None = None):
        super().__init__(message)
        self.trace = trace
