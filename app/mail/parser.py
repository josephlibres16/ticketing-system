"""Parse raw RFC 822 bytes (.eml files or Gmail raw payloads) into ParsedEmail."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from html.parser import HTMLParser

MAX_BODY_CHARS = 20_000
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 10 * 1024 * 1024
MAX_FILES = 5


@dataclass
class ParsedAttachment:
    filename: str
    content_type: str
    size_bytes: int
    stored: bool
    data: bytes | None = None


@dataclass
class ParsedEmail:
    message_id: str
    in_reply_to: str | None
    references: list[str]
    from_addr: str
    from_name: str | None
    to_addr: str
    subject: str
    body_text: str
    date: datetime | None
    attachments: list[ParsedAttachment] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)


def normalize_message_id(value: str | None) -> str | None:
    if not value:
        return None
    v = value.strip().strip("<>").strip().lower()
    return v or None


def _extract_ids(value: str | None) -> list[str]:
    if not value:
        return []
    found = re.findall(r"<([^<>\s]+)>", value)
    if not found:
        found = value.split()
    out = []
    for f in found:
        n = normalize_message_id(f)
        if n:
            out.append(n)
    return out


class _TextExtractor(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    p = _TextExtractor()
    p.feed(html)
    p.close()
    text = "".join(p.parts)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return "\n".join(line.strip() for line in text.splitlines()).strip()


_ON_WROTE = re.compile(r"^On .+ wrote:\s*$", re.IGNORECASE)
_ORIGINAL = re.compile(r"^-{3,}\s*Original Message\s*-{3,}\s*$", re.IGNORECASE)


def strip_quoted(text: str) -> str:
    """Cut quoted history: 'On ... wrote:', Original Message marker, or a run of '>' lines."""
    lines = text.splitlines()
    cut = None
    for i, line in enumerate(lines):
        s = line.strip()
        if _ON_WROTE.match(s) or _ORIGINAL.match(s):
            cut = i
            break
        # "On <date>, <name>\n<addr> wrote:" wrapped over two lines
        if s.startswith("On ") and i + 1 < len(lines) and _ON_WROTE.match(s + " " + lines[i + 1].strip()):
            cut = i
            break
        if s.startswith(">") and i + 1 < len(lines) and lines[i + 1].strip().startswith(">"):
            cut = i
            break
    kept = lines if cut is None else lines[:cut]
    result = "\n".join(kept).strip()
    return result if result else text.strip()


def sanitize_filename(name: str | None, fallback: str = "attachment") -> str:
    name = (name or "").replace("\\", "/").split("/")[-1]
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip("._") or fallback
    return name[:200]


def _body_text(msg: EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain",))
    if part is not None:
        try:
            text = part.get_content()
        except Exception:  # unknown charset etc.
            text = part.get_payload(decode=True).decode("utf-8", "replace")
        return text
    part = msg.get_body(preferencelist=("html",))
    if part is not None:
        try:
            return html_to_text(part.get_content())
        except Exception:
            return html_to_text(part.get_payload(decode=True).decode("utf-8", "replace"))
    return ""


def _attachments(msg: EmailMessage) -> list[ParsedAttachment]:
    out: list[ParsedAttachment] = []
    total = 0
    for part in msg.iter_attachments():
        if part.is_multipart():
            continue
        data = part.get_payload(decode=True) or b""
        size = len(data)
        stored = (
            len(out) < MAX_FILES and size <= MAX_FILE_BYTES and total + size <= MAX_TOTAL_BYTES
        )
        if stored:
            total += size
        out.append(
            ParsedAttachment(
                filename=sanitize_filename(part.get_filename()),
                content_type=(part.get_content_type() or "application/octet-stream")[:100],
                size_bytes=size,
                stored=stored,
                data=data if stored else None,
            )
        )
    return out


def parse_eml(raw: bytes) -> ParsedEmail:
    msg = BytesParser(policy=policy.default).parsebytes(raw)

    name, addr = parseaddr(str(msg.get("From", "")))
    from_addr = addr.strip().lower()
    to_pairs = getaddresses([str(msg.get("To", ""))])
    to_addr = (to_pairs[0][1].strip().lower() if to_pairs else "")

    subject = re.sub(r"\s+", " ", str(msg.get("Subject", "") or "")).strip()

    body = strip_quoted(_body_text(msg).replace("\r\n", "\n").replace("\r", "\n"))
    body = body[:MAX_BODY_CHARS]

    date = None
    if msg.get("Date"):
        try:
            date = parsedate_to_datetime(str(msg["Date"]))
        except (TypeError, ValueError):
            date = None

    message_id = normalize_message_id(str(msg.get("Message-ID", "") or ""))
    if not message_id:
        digest = hashlib.sha256(
            f"{from_addr}|{msg.get('Date', '')}|{subject}|{body}".encode("utf-8", "replace")
        ).hexdigest()
        message_id = f"{digest}@synthetic"

    in_reply_to_ids = _extract_ids(str(msg.get("In-Reply-To", "") or ""))
    headers = {k.lower(): str(v) for k, v in msg.items()}

    return ParsedEmail(
        message_id=message_id,
        in_reply_to=in_reply_to_ids[0] if in_reply_to_ids else None,
        references=_extract_ids(str(msg.get("References", "") or "")),
        from_addr=from_addr,
        from_name=name.strip() or None,
        to_addr=to_addr,
        subject=subject,
        body_text=body,
        date=date,
        attachments=_attachments(msg),
        headers=headers,
    )
