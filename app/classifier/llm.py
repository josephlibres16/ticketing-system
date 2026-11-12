"""Claude-backed classifier (forced tool call) and the keyword fallback wrapper (SPEC section 5)."""
from __future__ import annotations

import logging
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from app.classifier.base import Classification, Classifier, ClassifierError, EmailInput
from app.classifier.prompt import CLASSIFY_TOOL, SYSTEM_PROMPT

logger = logging.getLogger(__name__)

BODY_LIMIT = 6000
TOOL_NAME = CLASSIFY_TOOL["name"]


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


class ClaudeClassifier:
    """Calls Claude with a forced `record_classification` tool call.

    `client` may be injected (tests pass a stub); otherwise an `anthropic.Anthropic` is built.
    Any failure raises ClassifierError so FallbackClassifier can switch to keywords.
    """

    def __init__(
        self,
        api_key: str | None = None,
        model: str = "claude-haiku-5-5",
        client: Any | None = None,
        timeout: float = 12.0,
    ):
        self.model = model
        if client is None:
            import anthropic  # lazy: the keyword path must not need the SDK configured

            client = anthropic.Anthropic(api_key=api_key, timeout=timeout, max_retries=1)
        self.client = client

    def classify(self, email: EmailInput) -> Classification:
        try:
            response = self.client.messages.create(
                model=self.model,
                max_tokens=600,
                system=SYSTEM_PROMPT,
                tools=[CLASSIFY_TOOL],
                tool_choice={"type": "tool", "name": TOOL_NAME},
                messages=[{"role": "user", "content": build_user_block(email)}],
            )
        except Exception as exc:
            raise ClassifierError(f"Claude API call failed: {type(exc).__name__}: {exc}") from exc

        payload = None
        for block in getattr(response, "content", None) or []:
            if getattr(block, "type", None) == "tool_use" and getattr(block, "name", None) == TOOL_NAME:
                payload = getattr(block, "input", None)
                break
        if not isinstance(payload, dict):
            raise ClassifierError("Claude response had no record_classification tool call")

        try:
            out = _ToolOutput.model_validate(payload)
        except ValidationError as exc:
            raise ClassifierError(f"Invalid classification output: {exc.error_count()} error(s): {exc}") from exc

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
        )


class FallbackClassifier:
    """Use `primary`; on any exception fall back to `fallback` (logged, never raised)."""

    def __init__(self, primary: Classifier, fallback: Classifier):
        self.primary = primary
        self.fallback = fallback

    def classify(self, email: EmailInput) -> Classification:
        try:
            return self.primary.classify(email)
        except Exception as exc:
            logger.warning("primary classifier failed (%s); using fallback", exc)
            return self.fallback.classify(email)
