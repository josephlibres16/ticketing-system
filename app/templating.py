"""Jinja2 environment and the `render` helper (autoescape on for .html)."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.config import get_settings
from app.security import get_csrf_token

templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))


def localtime(dt: datetime | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if dt is None:
        return "-"
    return dt.astimezone(ZoneInfo(get_settings().DISPLAY_TZ)).strftime(fmt)


def label(value: str | None) -> str:
    return (value or "").replace("_", " ").capitalize()


templates.env.filters["localtime"] = localtime
templates.env.filters["label"] = label


def flash(request: Request, message: str) -> None:
    request.session["flash"] = message


def _admin_alerts(user) -> list:
    """Open system alerts for the admin banner: one small query, admins only, never raises."""
    if user is None or getattr(user, "role", None) != "admin":
        return []
    try:
        from sqlalchemy import select
        from sqlalchemy.orm import object_session

        from app.models import AdminAlert

        db = object_session(user)
        if db is None:
            return []
        return list(db.scalars(select(AdminAlert).where(AdminAlert.status == "open").order_by(AdminAlert.id)))
    except Exception:  # the banner must never break a page (e.g. table missing before migration)
        return []


def render(request: Request, name: str, context: dict | None = None, status_code: int = 200, user=None):
    ctx = {
        "csrf_token": get_csrf_token(request),
        "user": user,
        "flash": request.session.pop("flash", None),
    }
    ctx.update(context or {})
    if "admin_alerts" not in ctx:
        ctx["admin_alerts"] = _admin_alerts(user)
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)
