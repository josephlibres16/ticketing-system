"""GmailGateway: Gmail API over HTTPS (SPEC section 4).

The API service is built lazily on first use, so constructing the gateway never raises
and a bad credential only fails mail operations (the outbox then marks rows failed),
never a ticket change. Tests inject a fake `service`; no network is touched.
"""
from __future__ import annotations

import base64
import logging
import threading
from email.message import EmailMessage

from app.config import Settings
from app.mail.base import OutboundEmail, RawInbound, SendResult
from app.mail.parser import normalize_message_id

logger = logging.getLogger("app.mail.gmail")

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
TOKEN_URI = "https://oauth2.googleapis.com/token"
PROCESSED_LABEL = "ticketing-processed"
POLL_QUERY = f"in:inbox -label:{PROCESSED_LABEL} newer_than:3d"
MAX_RESULTS = 25


class GmailConfigError(RuntimeError):
    pass


def build_service(settings: Settings):
    """Build the Gmail API client from GMAIL_* settings (refresh-token flow)."""
    client_id = settings.GMAIL_CLIENT_ID.get_secret_value()
    client_secret = settings.GMAIL_CLIENT_SECRET.get_secret_value()
    refresh_token = settings.GMAIL_REFRESH_TOKEN.get_secret_value()
    if not (client_id and client_secret and refresh_token):
        raise GmailConfigError(
            "GMAIL_CLIENT_ID, GMAIL_CLIENT_SECRET and GMAIL_REFRESH_TOKEN must all be set for MAIL_BACKEND=gmail"
        )
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        client_id=client_id,
        client_secret=client_secret,
        token_uri=TOKEN_URI,
        scopes=SCOPES,
    )
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def _angle(message_id: str) -> str:
    v = message_id.strip()
    return v if v.startswith("<") else f"<{v.strip('<>')}>"


def _b64url_decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


class GmailGateway:
    logs_only = False

    def __init__(self, settings: Settings | None = None, service=None):
        if settings is None:
            from app.config import get_settings

            settings = get_settings()
        self._settings = settings
        self._service = service
        self._label_id_cache: str | None = None
        self._lock = threading.RLock()  # googleapiclient/httplib2 clients are not thread-safe

    @property
    def service(self):
        if self._service is None:
            self._service = build_service(self._settings)
        return self._service

    # ------------------------------------------------------------------ labels
    def _label_id(self) -> str:
        if self._label_id_cache:
            return self._label_id_cache
        labels = self.service.users().labels()
        for lab in labels.list(userId="me").execute().get("labels", []) or []:
            if lab.get("name") == PROCESSED_LABEL:
                self._label_id_cache = lab["id"]
                return self._label_id_cache
        created = labels.create(
            userId="me",
            body={"name": PROCESSED_LABEL, "labelListVisibility": "labelShow", "messageListVisibility": "show"},
        ).execute()
        self._label_id_cache = created["id"]
        return self._label_id_cache

    # ------------------------------------------------------------------ inbound
    def fetch_new(self) -> list[RawInbound]:
        with self._lock:
            messages = self.service.users().messages()
            resp = messages.list(userId="me", q=POLL_QUERY, maxResults=MAX_RESULTS).execute()
            out: list[RawInbound] = []
            for ref in resp.get("messages", []) or []:
                try:
                    full = messages.get(userId="me", id=ref["id"], format="raw").execute()
                    raw = _b64url_decode(full["raw"])
                except Exception as exc:  # one bad message must not block the rest
                    logger.warning("could not fetch gmail message %s: %s", ref.get("id"), exc)
                    continue
                out.append(RawInbound(raw=raw, gmail_id=ref["id"], thread_id=full.get("threadId") or ref.get("threadId")))
            out.reverse()  # list() is newest first; process oldest first
            return out

    def mark_processed(self, gmail_id: str) -> None:
        with self._lock:
            label = self._label_id()
            try:
                self.service.users().messages().modify(
                    userId="me", id=gmail_id, body={"addLabelIds": [label], "removeLabelIds": ["UNREAD"]}
                ).execute()
            except Exception:
                # the label may have been deleted in the Gmail UI: look it up again next time
                self._label_id_cache = None
                raise

    # ------------------------------------------------------------------ outbound
    def send(self, msg: OutboundEmail) -> SendResult:
        em = EmailMessage()  # default policy rejects header values containing newlines
        em["To"] = msg.to
        em["From"] = msg.from_addr or self._settings.SUPPORT_EMAIL
        em["Subject"] = msg.subject
        refs: list[str] = []
        for r in ([msg.in_reply_to] if msg.in_reply_to else []) + list(msg.references):
            if r and _angle(r) not in refs:
                refs.append(_angle(r))
        if msg.in_reply_to:
            em["In-Reply-To"] = _angle(msg.in_reply_to)
        if refs:
            em["References"] = " ".join(refs)
        if msg.auto_submitted:
            em["Auto-Submitted"] = "auto-replied"
        em.set_content(msg.body)

        body: dict = {"raw": base64.urlsafe_b64encode(em.as_bytes()).decode("ascii")}
        if msg.thread_id:
            body["threadId"] = msg.thread_id

        with self._lock:
            messages = self.service.users().messages()
            sent = messages.send(userId="me", body=body).execute()
            gmail_id = sent.get("id")
            message_id = None
            if gmail_id:
                try:  # read back the Message-Id Gmail assigned so reply threading rule 2 works
                    meta = messages.get(
                        userId="me", id=gmail_id, format="metadata", metadataHeaders=["Message-Id"]
                    ).execute()
                    for h in meta.get("payload", {}).get("headers", []) or []:
                        if h.get("name", "").lower() == "message-id":
                            message_id = normalize_message_id(h.get("value"))
                            break
                except Exception as exc:
                    logger.warning("sent gmail message %s but could not read back Message-Id: %s", gmail_id, exc)
        return SendResult(message_id=message_id, gmail_id=gmail_id, thread_id=sent.get("threadId") or msg.thread_id)
