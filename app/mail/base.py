from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class RawInbound:
    raw: bytes
    gmail_id: str | None = None
    thread_id: str | None = None


@dataclass
class OutboundEmail:
    to: str
    subject: str
    body: str
    from_addr: str = ""
    in_reply_to: str | None = None
    references: list[str] = field(default_factory=list)
    thread_id: str | None = None
    auto_submitted: bool = True


@dataclass
class SendResult:
    message_id: str | None
    gmail_id: str | None = None
    thread_id: str | None = None


class MailGateway(Protocol):
    def fetch_new(self) -> list[RawInbound]: ...

    def mark_processed(self, gmail_id: str) -> None: ...

    def send(self, msg: OutboundEmail) -> SendResult: ...
