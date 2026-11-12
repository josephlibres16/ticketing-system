"""Logging setup: INFO to stdout with time/level/logger. Never log secrets or email bodies."""
from __future__ import annotations

import logging
import sys

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_MARK = "_ticketing_stdout_handler"


def configure_logging(level: int = logging.INFO) -> None:
    """Idempotent: safe to call from every create_app()."""
    root = logging.getLogger()
    root.setLevel(level)
    if not any(getattr(h, _MARK, False) for h in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter(FORMAT))
        setattr(handler, _MARK, True)
        root.addHandler(handler)
    # HTTP client libraries can log request details at INFO/DEBUG; keep them quiet.
    for noisy in ("httpx", "httpcore", "anthropic", "googleapiclient.discovery_cache", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
