"""Admin pages. Every router with a non-GET route needs csrf_protect (architect rule)."""
from __future__ import annotations

import uuid
from email.message import EmailMessage
from email.utils import formatdate, parseaddr

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.classifier.factory import get_classifier
from app.config import get_settings
from app.db import get_db
from app.deps import get_mail_gateway
from app.mail.base import MailGateway
from app.models import User
from app.security import csrf_protect, require_role
from app.services import intake, outbox
from app.templating import flash, render

router = APIRouter(dependencies=[Depends(csrf_protect)])

MAX_EML_BYTES = 12 * 1024 * 1024
MAX_FIELD = 20_000


@router.get("/admin/ingest")
def ingest_form(request: Request, user: User = Depends(require_role("admin"))):
    return render(request, "admin_ingest.html", {"form": {}, "error": None}, user=user)


def _error(request, user, form, message):
    return render(request, "admin_ingest.html", {"form": form, "error": message}, status_code=400, user=user)


@router.post("/admin/ingest")
async def ingest_submit(
    request: Request,
    eml: UploadFile | None = File(None),
    from_addr: str = Form("", max_length=320),
    subject: str = Form("", max_length=300),
    body: str = Form("", max_length=MAX_FIELD),
    user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
    gateway: MailGateway = Depends(get_mail_gateway),
):
    """Run an uploaded .eml, or a pasted from/subject/body, through the normal intake pipeline."""
    settings = get_settings()
    form = {"from_addr": from_addr, "subject": subject, "body": body}

    raw: bytes | None = None
    if eml is not None and eml.filename:
        raw = await eml.read(MAX_EML_BYTES + 1)
        if len(raw) > MAX_EML_BYTES:
            return _error(request, user, form, "The .eml file is larger than 12 MB.")
        if not raw.strip():
            return _error(request, user, form, "The .eml file is empty.")
    else:
        sender = parseaddr(from_addr)[1].strip()
        if "@" not in sender or not body.strip():
            return _error(request, user, form, "Provide a .eml file, or a valid From address and a body.")
        try:
            m = EmailMessage()  # rejects header values containing newlines
            m["From"] = from_addr.strip()
            m["To"] = settings.SUPPORT_EMAIL
            m["Subject"] = subject.strip() or "(no subject)"
            m["Date"] = formatdate(localtime=False)
            m["Message-ID"] = f"<ingest-{uuid.uuid4().hex}@admin-ingest.local>"
            m.set_content(body)
            raw = m.as_bytes()
        except ValueError as exc:
            return _error(request, user, form, f"Invalid header value: {exc}")

    try:
        res = intake.process_inbound(db, raw, get_classifier(settings), gateway)
    except Exception as exc:  # bad input must not 500 the page
        db.rollback()
        return _error(request, user, form, f"Ingest failed: {type(exc).__name__}: {exc}")
    outbox.send_pending(db, gateway)

    if res.ticket is not None:
        flash(request, f"Ingest result: {res.action} ({res.ticket.number}).")
        return RedirectResponse(f"/tickets/{res.ticket.number}", status_code=303)
    flash(request, f"Ingest result: {res.action}" + (f" ({res.reason})." if res.reason else "."))
    return RedirectResponse("/admin/ingest", status_code=303)
