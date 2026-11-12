import threading

from app.config import Settings
from app.mail.base import MailGateway
from app.mail.console import ConsoleGateway

_lock = threading.Lock()
_gmail = None


def reset_gateway_cache() -> None:
    global _gmail
    with _lock:
        _gmail = None


def get_gateway(settings: Settings) -> MailGateway:
    """MAIL_BACKEND=console (default) or gmail. The Gmail gateway is shared (one API client, one lock)."""
    global _gmail
    backend = settings.MAIL_BACKEND.strip().lower()
    if backend == "console":
        return ConsoleGateway()
    if backend == "gmail":
        with _lock:
            if _gmail is None:
                from app.mail.gmail import GmailGateway

                _gmail = GmailGateway(settings)
            return _gmail
    raise ValueError(f"MAIL_BACKEND must be 'console' or 'gmail', got {settings.MAIL_BACKEND!r}")
