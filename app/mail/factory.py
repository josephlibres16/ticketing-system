from app.config import Settings
from app.mail.base import MailGateway
from app.mail.console import ConsoleGateway


def get_gateway(settings: Settings) -> MailGateway:
    """Day 1: console only. Day 3 adds GmailGateway for MAIL_BACKEND=gmail."""
    return ConsoleGateway()
