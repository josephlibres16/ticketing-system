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

    def find_sent(self, message_id: str) -> SendResult | None:
        return None

    def fetch_one(self, gmail_id: str) -> RawInbound:
        raise LookupError("console gateway has no inbox")

    def mark_failed(self, gmail_id: str) -> None:
        return None

    def unmark_failed(self, gmail_id: str) -> None:
        return None

    def send(self, msg: OutboundEmail) -> SendResult:
        message_id = msg.message_id or f"{uuid.uuid4().hex}@console.local"
        logger.info(
            "[console mail] To: %s | Subject: %s | In-Reply-To: %s\n%s",
            msg.to, msg.subject, msg.in_reply_to, msg.body,
        )
        return SendResult(message_id=message_id, gmail_id=None, thread_id=msg.thread_id)
