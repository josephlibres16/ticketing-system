"""Shared FastAPI dependencies (overridable in tests)."""
from app.config import get_settings
from app.mail.base import MailGateway
from app.mail.factory import get_gateway


def get_mail_gateway() -> MailGateway:
    return get_gateway(get_settings())
