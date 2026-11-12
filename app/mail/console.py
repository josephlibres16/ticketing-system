import logging
import uuid

from app.mail.base import OutboundEmail, RawInbound, SendResult

logger = logging.getLogger("app.mail.console")


class ConsoleGateway:
    """Dev gateway: no inbox; outbound mail is logged, not sent."""

    logs_only = True

    def fetch_new(self) -> list[RawInbound]:
        return []

    def mark_processed(self, gmail_id: str) -> None:
        return None

    def send(self, msg: OutboundEmail) -> SendResult:
        message_id = f"{uuid.uuid4().hex}@console.local"
        logger.info(
            "[console mail] To: %s | Subject: %s | In-Reply-To: %s\n%s",
            msg.to, msg.subject, msg.in_reply_to, msg.body,
        )
        return SendResult(message_id=message_id, gmail_id=None, thread_id=msg.thread_id)
