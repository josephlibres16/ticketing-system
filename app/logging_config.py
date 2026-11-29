"""Logging setup (SPEC 11.5): one JSON object per line in prod, plain text in dev.

Never log email bodies, subjects, addresses, query strings or secrets. The JSON formatter
only emits an allowlist of `extra` keys, so an accidental `extra={"body": ...}` is dropped.
"""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone

from app import logctx

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_MARK = "_ticketing_stdout_handler"

EXTRA_ALLOWLIST = (
    "event", "action", "department", "priority", "source", "model", "latency_ms", "attempts",
    "status", "count", "email_log_id", "gmail_id", "method", "path", "status_code",
    "duration_ms", "user_id",
)
REDACTED = "[redacted]"


def _secret_values() -> list[str]:
    """Literal values of every SecretStr setting (longest first so substrings do not leak)."""
    from pydantic import SecretStr

    from app.config import get_settings

    settings = get_settings()
    vals = []
    for name in type(settings).model_fields:
        v = getattr(settings, name, None)
        if isinstance(v, SecretStr) and v.get_secret_value():
            vals.append(v.get_secret_value())
    return sorted(set(vals), key=len, reverse=True)


def scrub(text: str, secrets: list[str] | None = None) -> str:
    for s in secrets if secrets is not None else _secret_values():
        text = text.replace(s, REDACTED)
    return text


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        secrets = _secret_values()
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc)
        out: dict = {
            "ts": ts.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": scrub(record.getMessage(), secrets),
        }
        out.update(logctx.current())
        for key in EXTRA_ALLOWLIST:
            if key in record.__dict__:
                val = record.__dict__[key]
                out[key] = scrub(val, secrets) if isinstance(val, str) else val
        if record.exc_info and record.exc_info[0] is not None:
            out["exc_type"] = record.exc_info[0].__name__
            out["exc"] = scrub(self.formatException(record.exc_info), secrets)
        return json.dumps(out, default=str, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return scrub(super().format(record))


def _use_json(fmt: str | None) -> bool:
    from app.config import get_settings

    s = get_settings()
    fmt = (fmt if fmt is not None else s.LOG_FORMAT).strip().lower()
    if fmt in ("json", "text"):
        return fmt == "json"
    return s.APP_ENV != "dev"  # default: json in prod, text in dev


def configure_logging(level: int = logging.INFO, fmt: str | None = None) -> None:
    """Idempotent: safe to call from every create_app()."""
    root = logging.getLogger()
    root.setLevel(level)
    formatter = JsonFormatter() if _use_json(fmt) else TextFormatter(FORMAT)
    existing = [h for h in root.handlers if getattr(h, _MARK, False)]
    if existing:
        for h in existing:
            h.setFormatter(formatter)
    else:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(formatter)
        setattr(handler, _MARK, True)
        root.addHandler(handler)
    # HTTP client libraries can log request details at INFO/DEBUG; keep them quiet.
    for noisy in ("httpx", "httpcore", "anthropic", "googleapiclient.discovery_cache", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
