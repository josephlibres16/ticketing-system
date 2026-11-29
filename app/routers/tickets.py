"""Ticket pages and actions. All mutations go through services/tickets.py."""
from __future__ import annotations

import re
import uuid
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload, undefer

from app.db import get_db
from app.deps import get_mail_gateway
from app.mail.base import MailGateway
from app.models import PRIORITIES, TICKET_STATUSES, Attachment, Department, EmailLog, Ticket, TicketStatusHistory, User
from app.security import csrf_protect, get_scoped_ticket, require_role, require_user, ticket_scope
from app.services import outbox
from app.services import tickets as svc
from app.templating import flash, render

router = APIRouter(dependencies=[Depends(csrf_protect)])

PAGE_SIZE = 25
MAX_TEXT = 10_000
_NONCE_RE = re.compile(r"[0-9a-f]{8,64}")
CONVERSATION_KINDS =("new_request", "requester_reply", "agent_reply", "auto_reply", "status_update")


def _like(term: str) -> str:
    esc = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{esc}%"


# ------------------------------------------------------------------ list pages
@router.get("/tickets")
def ticket_list(
    request: Request,
    status: str | None = None,
    priority: str | None = None,
    dept: str | None = None,
    assignee: str | None = None,
    q: str | None = None,
    page: int = Query(1, ge=1, le=100_000),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    conds = [ticket_scope(user)]
    filters: dict[str, str] = {}
    if status in TICKET_STATUSES:
        conds.append(Ticket.status == status)
        filters["status"] = status
    if priority in PRIORITIES:
        conds.append(Ticket.priority == priority)
        filters["priority"] = priority
    if dept:
        d = db.scalar(select(Department).where(Department.code == dept.upper()))
        conds.append(Ticket.department_id == (d.id if d else -1))
        filters["dept"] = dept.upper()
    if assignee == "me":
        conds.append(Ticket.assignee_id == user.id)
        filters["assignee"] = "me"
    if q and q.strip():
        pat = _like(q.strip()[:100])
        conds.append(
            or_(
                Ticket.subject.ilike(pat, escape="\\"),
                Ticket.number.ilike(pat, escape="\\"),
                Ticket.requester_email.ilike(pat, escape="\\"),
            )
        )
        filters["q"] = q.strip()[:100]

    total = db.scalar(select(func.count()).select_from(Ticket).where(*conds)) or 0
    rows = db.scalars(
        select(Ticket)
        .where(*conds)
        .options(selectinload(Ticket.department), selectinload(Ticket.assignee))
        .order_by(Ticket.created_at.desc(), Ticket.id.desc())
        .limit(PAGE_SIZE)
        .offset((page - 1) * PAGE_SIZE)
    ).all()
    pages = max(1, -(-total // PAGE_SIZE))
    ctx = {
        "tickets": rows,
        "total": total,
        "page": page,
        "pages": pages,
        "filters": filters,
        "base_qs": urlencode(filters),
        "statuses": TICKET_STATUSES,
        "priorities": PRIORITIES,
        "departments": db.scalars(select(Department).order_by(Department.code)).all(),
    }
    template = "partials/_ticket_rows.html" if request.headers.get("HX-Request") else "ticket_list.html"
    return render(request, template, ctx, user=user)


@router.get("/triage")
def triage_queue(
    request: Request,
    user: User = Depends(require_role("lead", "admin")),
    db: Session = Depends(get_db),
):
    rows = db.scalars(
        select(Ticket)
        .where(ticket_scope(user), Ticket.status == "triage")
        .order_by(Ticket.created_at, Ticket.id)
    ).all()
    departments = db.scalars(select(Department).order_by(Department.code)).all()
    return render(request, "triage.html", {"tickets": rows, "departments": departments}, user=user)


# ------------------------------------------------------------------ detail
def _detail_context(db: Session, user: User, ticket: Ticket, error: str | None = None) -> dict:
    conversation = db.scalars(
        select(EmailLog)
        .where(EmailLog.ticket_id == ticket.id, EmailLog.kind.in_(CONVERSATION_KINDS))
        .order_by(EmailLog.created_at, EmailLog.id)
    ).all()
    timeline = db.scalars(
        select(TicketStatusHistory)
        .where(TicketStatusHistory.ticket_id == ticket.id)
        .order_by(TicketStatusHistory.created_at, TicketStatusHistory.id)
    ).all()
    attachments = db.scalars(
        select(Attachment).where(Attachment.ticket_id == ticket.id).order_by(Attachment.id)
    ).all()
    assignable = []
    if ticket.department_id is not None:
        assignable = db.scalars(
            select(User)
            .where(
                User.department_id == ticket.department_id,
                User.is_active.is_(True),
                User.role.in_(("agent", "lead")),
            )
            .order_by(User.name)
        ).all()
    next_statuses = sorted(svc.ALLOWED_TRANSITIONS.get(ticket.status, set())) if ticket.department_id else []
    return {
        "ticket": ticket,
        "department": db.get(Department, ticket.department_id) if ticket.department_id else None,
        "assignee": db.get(User, ticket.assignee_id) if ticket.assignee_id else None,
        "conversation": conversation,
        "timeline": timeline,
        "attachments": attachments,
        "assignable": assignable,
        "next_statuses": next_statuses,
        "priorities": PRIORITIES,
        "departments": db.scalars(select(Department).order_by(Department.code)).all(),
        "can_reroute": user.role in ("lead", "admin"),
        "error": error,
        "reply_nonce": uuid.uuid4().hex,  # idempotency key for the reply form (SPEC 11.1)
    }


@router.get("/tickets/{number}")
def ticket_detail(
    request: Request,
    number: str,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    ticket = get_scoped_ticket(db, user, number)
    return render(request, "ticket_detail.html", _detail_context(db, user, ticket), user=user)


_SAFE_TYPE = re.compile(r"^[A-Za-z0-9][\w.+-]*/[A-Za-z0-9][\w.+-]*$")


@router.get("/attachments/{attachment_id}")
def download_attachment(
    attachment_id: int,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    """Download an attachment, scoped through its ticket. Always a download, never rendered inline."""
    att = db.scalar(
        select(Attachment)
        .join(Ticket, Ticket.id == Attachment.ticket_id)
        .where(Attachment.id == attachment_id, ticket_scope(user))
        .options(undefer(Attachment.data))
    )
    if att is None or not att.stored or att.data is None:
        raise HTTPException(status_code=404, detail="Attachment not found")
    ctype = att.content_type if _SAFE_TYPE.match(att.content_type or "") else "application/octet-stream"
    return Response(
        content=att.data,
        media_type=ctype,
        headers={
            "Content-Disposition": f'attachment; filename="{att.filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


# ------------------------------------------------------------------ actions
def _done(request: Request, ticket: Ticket, message: str) -> Response:
    flash(request, message)
    url = f"/tickets/{ticket.number}"
    if request.headers.get("HX-Request"):
        return Response(status_code=200, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


def _apply(request, db, gateway, user, ticket, message, fn) -> Response:
    """Run a service mutation, commit, flush outbox. InvalidChange -> 400 with the detail page."""
    try:
        fn()
        db.commit()
    except svc.InvalidChange as exc:
        db.rollback()
        return render(
            request, "ticket_detail.html", _detail_context(db, user, ticket, error=str(exc)),
            status_code=400, user=user,
        )
    outbox.send_pending(db, gateway)  # a mail failure never undoes the change
    return _done(request, ticket, message)


@router.post("/tickets/{number}/status")
def change_status(
    request: Request,
    number: str,
    to_status: str = Form(...),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    gateway: MailGateway = Depends(get_mail_gateway),
):
    ticket = get_scoped_ticket(db, user, number)

    def go():
        if ticket.department_id is None:
            raise svc.InvalidChange("Set a department before changing status")
        svc.transition(db, ticket, to_status, user)

    return _apply(request, db, gateway, user, ticket, f"Status changed to {to_status}.", go)


@router.post("/tickets/{number}/assign")
def assign_ticket(
    request: Request,
    number: str,
    assignee_id: str = Form(...),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    gateway: MailGateway = Depends(get_mail_gateway),
):
    ticket = get_scoped_ticket(db, user, number)

    def go():
        if assignee_id == "me":
            target = user
        elif assignee_id.isdigit():
            target = db.get(User, int(assignee_id))
        else:
            target = None
        if target is None:
            raise svc.InvalidChange("Unknown assignee")
        svc.assign(db, ticket, target, user)

    return _apply(request, db, gateway, user, ticket, "Assignee updated.", go)


@router.post("/tickets/{number}/priority")
def change_priority(
    request: Request,
    number: str,
    priority: str = Form(...),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    gateway: MailGateway = Depends(get_mail_gateway),
):
    ticket = get_scoped_ticket(db, user, number)
    return _apply(
        request, db, gateway, user, ticket, "Priority updated.",
        lambda: svc.set_priority(db, ticket, priority, user),
    )


@router.post("/tickets/{number}/department")
def change_department(
    request: Request,
    number: str,
    department_id: int = Form(...),
    user: User = Depends(require_role("lead", "admin")),
    db: Session = Depends(get_db),
    gateway: MailGateway = Depends(get_mail_gateway),
):
    ticket = get_scoped_ticket(db, user, number)

    def go():
        dept = db.get(Department, department_id)
        if dept is None:
            raise svc.InvalidChange("Unknown department")
        svc.change_department(db, ticket, dept, user)

    return _apply(request, db, gateway, user, ticket, "Department updated.", go)


@router.post("/tickets/{number}/reply")
def reply(
    request: Request,
    number: str,
    body: str = Form(..., max_length=MAX_TEXT),
    idem: str = Form("", max_length=64),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    gateway: MailGateway = Depends(get_mail_gateway),
):
    ticket = get_scoped_ticket(db, user, number)
    nonce = idem if _NONCE_RE.fullmatch(idem) else None  # absent/garbled nonce: keyed by history id instead
    sent: list = []

    def go():
        sent.append(svc.post_reply(db, ticket, body, user, idem=nonce))

    try:
        go()
        db.commit()
    except svc.InvalidChange as exc:
        db.rollback()
        return render(
            request, "ticket_detail.html", _detail_context(db, user, ticket, error=str(exc)),
            status_code=400, user=user,
        )
    except IntegrityError:  # lost a double-submit race on the dedupe key: the other request sent it
        db.rollback()
        return _done(request, ticket, "Reply already sent.")
    if sent[0] is None:  # repeat submit of the same form: nothing was written
        db.rollback()
        return _done(request, ticket, "Reply already sent.")
    outbox.send_pending(db, gateway)
    return _done(request, ticket, "Reply sent.")


@router.post("/tickets/{number}/notes")
def note(
    request: Request,
    number: str,
    body: str = Form(..., max_length=MAX_TEXT),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
    gateway: MailGateway = Depends(get_mail_gateway),
):
    ticket = get_scoped_ticket(db, user, number)
    return _apply(request, db, gateway, user, ticket, "Note added.", lambda: svc.add_note(db, ticket, body, user))
