"""Password hashing, sessions, CSRF, role/department guards, login throttle."""
from __future__ import annotations

import hmac
import secrets
import threading
import time
from collections import deque

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import Depends, HTTPException, Request
from sqlalchemy import false, or_, select, true
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import Ticket, User

_hasher = PasswordHasher()  # argon2id by default
_DUMMY_HASH = _hasher.hash("not-a-real-password")  # equalises timing for unknown emails


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


# ---------------------------------------------------------------- login throttle
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 15 * 60

_failures: dict[str, deque[float]] = {}
_failures_lock = threading.Lock()


def _recent(email: str, now: float) -> deque[float]:
    q = _failures.setdefault(email, deque())
    while q and now - q[0] > LOGIN_WINDOW_SECONDS:
        q.popleft()
    if not q:
        _failures.pop(email, None)
    return q


_MAX_TRACKED_EMAILS = 5000


def _key(email: str) -> str:
    return email.strip().lower()[:255]


def login_locked(email: str, now: float | None = None) -> bool:
    now = time.monotonic() if now is None else now
    with _failures_lock:
        return len(_recent(_key(email), now)) >= LOGIN_MAX_FAILURES


def record_login_failure(email: str, now: float | None = None) -> None:
    now = time.monotonic() if now is None else now
    email = _key(email)
    with _failures_lock:
        if email not in _failures and len(_failures) >= _MAX_TRACKED_EMAILS:
            # Bound memory without ever dropping an active lock (flooding with random
            # emails must not unlock a targeted account): drop expired entries first,
            # then entries that are not locked; if everything is locked, track nothing new.
            for k in list(_failures):
                _recent(k, now)
            if len(_failures) >= _MAX_TRACKED_EMAILS:
                for k in [k for k, q in _failures.items() if len(q) < LOGIN_MAX_FAILURES]:
                    del _failures[k]
            if len(_failures) >= _MAX_TRACKED_EMAILS:
                return
        _failures.setdefault(email, deque()).append(now)


def clear_login_failures(email: str) -> None:
    with _failures_lock:
        _failures.pop(_key(email), None)


def reset_login_throttle() -> None:
    with _failures_lock:
        _failures.clear()


def authenticate(db: Session, email: str, password: str) -> User | None:
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None:
        verify_password(password, _DUMMY_HASH)
        return None
    if not verify_password(password, user.password_hash) or not user.is_active:
        return None
    return user


# ---------------------------------------------------------------- sessions / guards
class NotAuthenticated(Exception):
    """Raised by require_user; main.py turns it into a redirect to /login."""


def start_session(request: Request, user: User) -> None:
    """Clear the old session and issue a fresh one (new CSRF token) for `user`."""
    request.session.clear()
    request.session["user_id"] = user.id
    request.session["csrf"] = secrets.token_urlsafe(32)


def require_user(request: Request, db: Session = Depends(get_db)) -> User:
    uid = request.session.get("user_id")
    user = db.get(User, uid) if isinstance(uid, int) else None
    if user is None or not user.is_active:
        request.session.clear()
        raise NotAuthenticated()
    return user


def require_role(*roles: str):
    def dep(user: User = Depends(require_user)) -> User:
        if user.role not in roles:
            raise HTTPException(status_code=403, detail="Forbidden")
        return user

    return dep


def ticket_scope(user: User):
    """SQLAlchemy filter for the tickets this user may see (SPEC section 7)."""
    if user.role == "admin":
        return true()
    is_triage = Ticket.status == "triage"
    if user.department_id is None:
        # a lead without a department still triages; an agent without one sees nothing
        return is_triage if user.role == "lead" else false()
    in_dept = Ticket.department_id == user.department_id
    if user.role == "lead":
        return or_(in_dept, is_triage)
    if user.role == "agent":
        return in_dept
    return false()  # unknown role: fail closed


def get_scoped_ticket(db: Session, user: User, number: str) -> Ticket:
    """Fetch a ticket the user may see, else 404 (never 403: do not leak existence)."""
    ticket = db.scalar(select(Ticket).where(Ticket.number == number.strip().upper(), ticket_scope(user)))
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found")
    return ticket


# ---------------------------------------------------------------- CSRF
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def get_csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


async def csrf_protect(request: Request) -> None:
    """Dependency: non-GET requests need the session token in `X-CSRF-Token` or form field `csrf_token`."""
    if request.method in _SAFE_METHODS:
        return
    expected = request.session.get("csrf")
    supplied = request.headers.get("x-csrf-token")
    if not supplied:
        ctype = request.headers.get("content-type", "")
        if ctype.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
            form = await request.form()
            value = form.get("csrf_token")
            supplied = value if isinstance(value, str) else None
    if not expected or not supplied or not hmac.compare_digest(supplied.encode(), str(expected).encode()):
        raise HTTPException(status_code=403, detail="CSRF token missing or invalid")
