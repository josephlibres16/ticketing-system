"""Claude-backed classifier (tool call) and the keyword fallback wrapper (SPEC sections 5, 11.4, 11.6)."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import threading
import time
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from app.classifier.base import Classification, Classifier, ClassifierError, EmailInput
from app.classifier.prompt import CLASSIFY_TOOL, PROMPT_HASH, PROMPT_VERSION, SYSTEM_PROMPT

logger = logging.getLogger(__name__)

BODY_LIMIT = 6000
MAX_TOKENS = 2000
RAW_RESPONSE_LIMIT = 8 * 1024
TOOL_NAME = CLASSIFY_TOOL["name"]
EFFORTS = ("low", "medium", "high")


class _ToolOutput(BaseModel):
    """Validation of the model's tool input: enums and 0..1 ranges are enforced here."""

    model_config = ConfigDict(extra="ignore")

    is_request: StrictBool
    department: Literal["IT", "HR", "FIN", "UNCLEAR"]
    # strict: a string or boolean "confidence" is invalid output, not something to coerce
    department_confidence: float = Field(ge=0, le=1, strict=True)
    priority: Literal["low", "medium", "high", "urgent"]
    priority_confidence: float = Field(ge=0, le=1, strict=True)
    summary: str
    signals: list[str] = Field(default_factory=list)
    reasoning: str


def _esc(text: str) -> str:
    # keep sender-controlled text from closing or forging our XML-ish delimiters
    return text.replace("<", "&lt;").replace(">", "&gt;")


def build_user_block(email: EmailInput) -> str:
    names = ", ".join(email.attachment_names) if email.attachment_names else "none"
    return (
        "<email>\n"
        f"<from>{_esc(email.sender)}</from>\n"
        f"<subject>{_esc(email.subject)}</subject>\n"
        f"<attachments>{_esc(names)}</attachments>\n"
        "<body>\n"
        f"{_esc(email.body[:BODY_LIMIT])}\n"
        "</body>\n"
        "</email>"
    )


def input_fingerprint(email: EmailInput) -> tuple[str, int]:
    """(sha256 of the user block, its length): identifies the same email without storing it."""
    block = build_user_block(email)
    return hashlib.sha256(block.encode("utf-8")).hexdigest(), len(block)


def _validation_summary(exc: ValidationError) -> str:
    """Field locations and error types only: pydantic messages can echo (and so quote) the email."""
    errs = exc.errors(include_input=False, include_url=False)
    parts = [f"{'.'.join(str(p) for p in e.get('loc', ())) or '<root>'}:{e.get('type')}" for e in errs]
    return f"{len(errs)} error(s): " + ", ".join(parts[:10])


def forced_tool_choice(model: str) -> dict:
    """Forced tool_choice only for Haiku; Sonnet 5.5 / Opus 5.5 reject it with a 400."""
    if model.startswith("claude-haiku-"):
        return {"type": "tool", "name": TOOL_NAME}
    return {"type": "auto"}


class ClaudeClassifier:
    """Calls Claude with the `record_classification` tool.

    `client` may be injected (tests pass a stub); otherwise an `anthropic.Anthropic` is built.
    Any failure raises ClassifierError (carrying a diagnostic `trace`) so FallbackClassifier
    can switch to keywords.
    """

    def __init__(
        self,
        api_key: str | None = None,
        model: str = "claude-haiku-5-5",
        client: Any | None = None,
        timeout: float = 12.0,
        effort: str = "low",
    ):
        self.model = model
        self.effort = effort
        if client is None:
            import anthropic  # lazy: the keyword path must not need the SDK configured

            client = anthropic.Anthropic(api_key=api_key, timeout=timeout, max_retries=1)
        self.client = client

    def classify(self, email: EmailInput) -> Classification:
        input_hash, input_chars = input_fingerprint(email)
        trace: dict = {
            "source": "llm", "model": self.model, "prompt_version": PROMPT_VERSION, "prompt_hash": PROMPT_HASH,
            "input_hash": input_hash, "input_chars": input_chars, "parsed_ok": False,
            "stop_reason": None, "input_tokens": None, "output_tokens": None, "request_id": None,
            "error": None, "raw_response": None, "latency_ms": 0,
        }
        started = time.perf_counter()

        def fail(message: str) -> ClassifierError:
            trace["error"] = message[:500]
            trace["latency_ms"] = trace["latency_ms"] or int((time.perf_counter() - started) * 1000)
            return ClassifierError(message, trace)

        # no temperature: non-default values 400 on Haiku 5.5 and Sonnet 5.5
        try:
            response = self.client.messages.create(
                model=self.model,
                max_tokens=MAX_TOKENS,
                system=SYSTEM_PROMPT,
                tools=[CLASSIFY_TOOL],
                tool_choice=forced_tool_choice(self.model),
                output_config={"effort": self.effort},
                messages=[{"role": "user", "content": build_user_block(email)}],
            )
        except Exception as exc:
            raise fail(f"Claude API call failed: {type(exc).__name__}: {exc}") from exc

        trace["latency_ms"] = int((time.perf_counter() - started) * 1000)
        trace["stop_reason"] = getattr(response, "stop_reason", None)
        usage = getattr(response, "usage", None)
        trace["input_tokens"] = getattr(usage, "input_tokens", None)
        trace["output_tokens"] = getattr(usage, "output_tokens", None)
        trace["request_id"] = getattr(response, "_request_id", None)

        if trace["stop_reason"] == "refusal":
            raise fail("Claude refused to classify this email")

        payload = None
        for block in getattr(response, "content", None) or []:  # thinking blocks may come first
            if getattr(block, "type", None) == "tool_use" and getattr(block, "name", None) == TOOL_NAME:
                payload = getattr(block, "input", None)
                break
        if not isinstance(payload, dict):
            raise fail("Claude response had no record_classification tool call")
        try:
            trace["raw_response"] = json.dumps(payload, default=str)[:RAW_RESPONSE_LIMIT]
        except (TypeError, ValueError):
            pass

        try:
            out = _ToolOutput.model_validate(payload)
        except ValidationError as exc:
            raise fail(f"Invalid classification output: {_validation_summary(exc)}") from None

        trace["parsed_ok"] = True
        return Classification(
            department=out.department,
            department_confidence=out.department_confidence,
            priority=out.priority,
            priority_confidence=out.priority_confidence,
            # single line: the summary is echoed into the auto-reply email and the UI
            summary=" ".join(out.summary.split())[:120],
            reasoning=out.reasoning,
            signals=tuple(out.signals[:5]),
            is_request=out.is_request,
            source="llm",
            model=self.model,
            raw=payload,
            trace=trace,
        )


class CircuitBreaker:
    """Opens after `threshold` consecutive failures and stays open for `cooldown` seconds."""

    def __init__(self, threshold: int = 3, cooldown: float = 300.0, clock: Callable[[], float] = time.monotonic):
        self.threshold, self.cooldown, self.clock = threshold, cooldown, clock
        self._failures = 0
        self._open_until = 0.0
        self._lock = threading.Lock()

    def is_open(self) -> bool:
        with self._lock:
            if self._open_until and self.clock() >= self._open_until:
                self._open_until = 0.0  # half-open: let the next call try again
                self._failures = self.threshold - 1  # one more failure re-opens it
            return self._open_until > 0

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._open_until = 0.0

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.threshold:
                self._open_until = self.clock() + self.cooldown

    def reset(self) -> None:
        self.record_success()


DEFAULT_BREAKER = CircuitBreaker()


class FallbackClassifier:
    """Use `primary`; on any exception fall back to `fallback` (logged, never raised).

    `breaker`: None/True = the module-level breaker, False = none (the eval), or an instance.
    """

    def __init__(self, primary: Classifier, fallback: Classifier, breaker: CircuitBreaker | bool | None = None):
        self.primary = primary
        self.fallback = fallback
        if breaker is None or breaker is True:
            breaker = DEFAULT_BREAKER
        self.breaker: CircuitBreaker | None = breaker or None

    def _fallback(self, email: EmailInput, trace: dict) -> Classification:
        c = self.fallback.classify(email)
        return dataclasses.replace(c, trace={**trace, "source": "fallback"})

    def classify(self, email: EmailInput) -> Classification:
        if self.breaker is not None and self.breaker.is_open():
            logger.warning("LLM circuit open; using fallback", extra={"event": "circuit_open"})
            input_hash, input_chars = input_fingerprint(email)
            return self._fallback(email, {
                "model": getattr(self.primary, "model", None), "prompt_version": PROMPT_VERSION,
                "prompt_hash": PROMPT_HASH, "input_hash": input_hash, "input_chars": input_chars,
                "parsed_ok": False, "error": "circuit_open", "latency_ms": 0,
            })
        try:
            c = self.primary.classify(email)
        except Exception as exc:
            if self.breaker is not None:
                self.breaker.record_failure()
            logger.warning("primary classifier failed (%s); using fallback", type(exc).__name__)
            trace = dict(getattr(exc, "trace", None) or {})
            trace.setdefault("error", f"{type(exc).__name__}: {exc}"[:500])
            return self._fallback(email, trace)
        if self.breaker is not None:
            self.breaker.record_success()
        return c
