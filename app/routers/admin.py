"""Admin pages. Every router with a non-GET route needs csrf_protect (architect rule)."""
from __future__ import annotations

import re
import uuid
from email.message import EmailMessage
from email.utils import formatdate, parseaddr
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.classifier.factory import get_classifier
from app.config import get_settings
from app.db import get_db
from app.deps import get_mail_gateway
from app.mail.base import MailGateway
from datetime import timedelta

from app.db import utcnow
from app.models import (
    EMAIL_DIRECTIONS, EMAIL_STATUSES, USER_ROLES, AdminAlert, Department, EmailLog, FailedJob, Ticket, User,
)
from app.scheduler import last_success
from app.security import csrf_protect, hash_password, require_role
from app.services import health, intake, outbox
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


# ------------------------------------------------------------------ users
MIN_PASSWORD = 12
MAX_PASSWORD = 200
EMAIL_RE = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+$")


def _users_page(request: Request, db: Session, user: User, form: dict | None = None, error: str | None = None,
                status_code: int = 200):
    users = db.scalars(select(User).order_by(User.is_active.desc(), User.role, User.email)).all()
    departments = db.scalars(select(Department).order_by(Department.code)).all()
    dept_codes = {d.id: d.code for d in departments}
    return render(
        request, "admin_users.html",
        {"users": users, "departments": departments, "dept_codes": dept_codes, "roles": USER_ROLES,
         "form": form or {}, "error": error},
        status_code=status_code, user=user,
    )


@router.get("/admin/users")
def users_list(request: Request, user: User = Depends(require_role("admin")), db: Session = Depends(get_db)):
    return _users_page(request, db, user)


@router.post("/admin/users")
def users_create(
    request: Request,
    name: str = Form("", max_length=120),
    email: str = Form("", max_length=255),
    role: str = Form(""),
    department_id: str = Form(""),
    password: str = Form("", max_length=MAX_PASSWORD),
    user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    form = {"name": name, "email": email, "role": role, "department_id": department_id}

    def fail(message: str):
        return _users_page(request, db, user, form=form, error=message, status_code=400)

    name = name.strip()
    email = email.strip().lower()
    if not name:
        return fail("Name is required.")
    if not EMAIL_RE.match(email):
        return fail("Enter a valid email address.")
    if role not in USER_ROLES:
        return fail("Choose a role.")
    if len(password) < MIN_PASSWORD:
        return fail(f"Temporary password must be at least {MIN_PASSWORD} characters.")

    dept = None
    if role == "admin":
        if department_id.strip():
            return fail("Admins have no department.")
    else:
        if not department_id.strip().isdigit():
            return fail("Leads and agents need a department.")
        dept = db.get(Department, int(department_id))
        if dept is None:
            return fail("Unknown department.")

    if db.scalar(select(User.id).where(User.email == email)) is not None:
        return fail("A user with that email already exists.")

    db.add(User(
        email=email, name=name, password_hash=hash_password(password), role=role,
        department_id=dept.id if dept else None, is_active=True,
    ))
    try:
        db.commit()
    except IntegrityError:  # lost a race on the unique email
        db.rollback()
        return fail("A user with that email already exists.")
    flash(request, f"User {email} created.")
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/admin/users/{user_id}/toggle")
def users_toggle(
    user_id: int,
    request: Request,
    user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if target.id == user.id and target.is_active:
        return _users_page(request, db, user, error="You cannot deactivate your own account.", status_code=400)
    target.is_active = not target.is_active
    db.commit()
    flash(request, f"{target.email} {'activated' if target.is_active else 'deactivated'}.")
    return RedirectResponse("/admin/users", status_code=303)


# ------------------------------------------------------------------ email log
EMAILS_PAGE_SIZE = 50


@router.get("/admin/emails")
def emails_list(
    request: Request,
    direction: str | None = None,
    status: str | None = None,
    page: int = Query(1, ge=1, le=100_000),
    user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    conds = []
    filters: dict[str, str] = {}
    if direction in EMAIL_DIRECTIONS:
        conds.append(EmailLog.direction == direction)
        filters["direction"] = direction
    if status in EMAIL_STATUSES:
        conds.append(EmailLog.status == status)
        filters["status"] = status
    total = db.scalar(select(func.count()).select_from(EmailLog).where(*conds)) or 0
    pages = max(1, -(-total // EMAILS_PAGE_SIZE))
    rows = db.execute(
        select(EmailLog, Ticket.number)
        .join(Ticket, Ticket.id == EmailLog.ticket_id, isouter=True)
        .where(*conds)
        .order_by(EmailLog.created_at.desc(), EmailLog.id.desc())
        .limit(EMAILS_PAGE_SIZE)
        .offset((page - 1) * EMAILS_PAGE_SIZE)
    ).all()
    base = urlencode(filters)
    return render(
        request, "admin_emails.html",
        {
            "rows": rows, "filters": filters, "page": page, "pages": pages, "total": total,
            "directions": EMAIL_DIRECTIONS, "statuses": EMAIL_STATUSES,
            "prev_url": f"/admin/emails?{base}{'&' if base else ''}page={page - 1}" if page > 1 else None,
            "next_url": f"/admin/emails?{base}{'&' if base else ''}page={page + 1}" if page < pages else None,
        },
        user=user,
    )


RETRY_FAILED_WINDOW = timedelta(days=7)


def _requeue(row: EmailLog) -> None:
    row.status, row.attempts, row.next_attempt_at, row.error = "queued", 0, None, None


@router.post("/admin/emails/retry-failed")
def emails_retry_failed(
    request: Request,
    user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
    gateway: MailGateway = Depends(get_mail_gateway),
):
    """Requeue every failed outbound email from the last 7 days (older ones do more harm than good)."""
    cutoff = utcnow() - RETRY_FAILED_WINDOW
    rows = db.scalars(
        select(EmailLog).where(
            EmailLog.direction == "outbound", EmailLog.status == "failed", EmailLog.created_at >= cutoff
        )
    ).all()
    for r in rows:
        _requeue(r)
    db.commit()
    outbox.send_pending(db, gateway)
    flash(request, f"Requeued {len(rows)} failed email(s).")
    return RedirectResponse("/admin/emails", status_code=303)


@router.post("/admin/emails/{email_id}/retry")
def email_retry(
    email_id: int,
    request: Request,
    user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
    gateway: MailGateway = Depends(get_mail_gateway),
):
    row = db.get(EmailLog, email_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Email not found")
    if row.direction != "outbound" or row.status != "failed":
        flash(request, "Only failed outbound emails can be retried.")
        return RedirectResponse("/admin/emails", status_code=303)
    _requeue(row)
    db.commit()
    outbox.send_pending(db, gateway)
    flash(request, "Email requeued.")
    return RedirectResponse("/admin/emails", status_code=303)


# ------------------------------------------------------------------ health
RECENT_JOBS = 20


@router.get("/admin/health")
def health_page(request: Request, user: User = Depends(require_role("admin")), db: Session = Depends(get_db)):
    open_jobs = db.scalars(
        select(FailedJob).where(FailedJob.status == "open").order_by(FailedJob.last_failed_at.desc())
    ).all()
    recent_jobs = db.scalars(
        select(FailedJob).where(FailedJob.status != "open").order_by(FailedJob.last_failed_at.desc()).limit(RECENT_JOBS)
    ).all()
    failed_recent = db.scalar(
        select(func.count()).select_from(EmailLog).where(
            EmailLog.direction == "outbound", EmailLog.status == "failed",
            EmailLog.created_at >= utcnow() - RETRY_FAILED_WINDOW,
        )
    ) or 0
    return render(
        request, "admin_health.html",
        {
            "alerts": health.open_alerts(db),
            "open_jobs": open_jobs,
            "recent_jobs": recent_jobs,
            "outbox_counts": health.outbox_counts(db),
            "failed_recent": failed_recent,
            "last_success": last_success(),
        },
        user=user,
    )


@router.post("/admin/health/alerts/{alert_id}/acknowledge")
def alert_acknowledge(
    alert_id: int,
    request: Request,
    user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    alert = db.get(AdminAlert, alert_id)
    if alert is None:
        raise HTTPException(status_code=404, detail="Alert not found")
    health.resolve_alert(db, alert.key, by_user=user)
    flash(request, "Alert acknowledged.")
    return RedirectResponse("/admin/health", status_code=303)


@router.post("/admin/health/jobs/{job_id}/dismiss")
def job_dismiss(
    job_id: int,
    request: Request,
    user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    job = db.get(FailedJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status == "open":
        health.dismiss(db, job, user)
        db.commit()
        if job.job == "intake":
            health.sync_intake_alert(db)
        flash(request, "Dismissed. The message stays labelled ticketing-failed in Gmail.")
    return RedirectResponse("/admin/health", status_code=303)


@router.post("/admin/health/jobs/{job_id}/retry")
def job_retry(
    job_id: int,
    request: Request,
    user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
    gateway: MailGateway = Depends(get_mail_gateway),
):
    """Re-run intake for one failed message, fetched by Gmail id (works past the 3-day poll window)."""
    job = db.get(FailedJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.job != "intake" or job.status != "open" or not job.ref:
        flash(request, "Only open intake failures can be retried here.")
        return RedirectResponse("/admin/health", status_code=303)
    ref = job.ref
    try:
        raw = gateway.fetch_one(ref)
        res = intake.process_inbound(db, raw, get_classifier(get_settings()), gateway)
        gateway.mark_processed(ref)
        try:
            gateway.unmark_failed(ref)
        except Exception:  # the ticket exists; a stale label is harmless
            pass
    except Exception as exc:
        db.rollback()
        health.record_failure(db, "intake", ref, exc)
        flash(request, f"Retry failed: {type(exc).__name__}: {str(exc)[:200]}")
        return RedirectResponse("/admin/health", status_code=303)
    health.resolve(db, f"intake:{ref}", by_user=user)
    health.sync_intake_alert(db)
    outbox.send_pending(db, gateway)
    flash(request, f"Retried successfully: {res.action}" + (f" ({res.ticket.number})." if res.ticket else "."))
    return RedirectResponse("/admin/health", status_code=303)
