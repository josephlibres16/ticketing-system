from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import User
from app.security import (
    authenticate,
    clear_login_failures,
    csrf_protect,
    login_locked,
    record_login_failure,
    require_user,
    start_session,
)
from app.templating import render

router = APIRouter(dependencies=[Depends(csrf_protect)])

GENERIC_ERROR = "Invalid email or password."


@router.get("/login")
def login_page(request: Request):
    if request.session.get("user_id"):
        return RedirectResponse("/", status_code=303)
    return render(request, "login.html")


@router.post("/login")
def login(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    email = email.strip().lower()
    if login_locked(email):
        return render(request, "login.html", {"error": "Too many failed attempts. Try again in 15 minutes."}, 429)
    user = authenticate(db, email, password)
    if user is None:
        record_login_failure(email)
        return render(request, "login.html", {"error": GENERIC_ERROR, "email": email}, 401)
    clear_login_failures(email)
    start_session(request, user)  # old session cleared, new CSRF token
    return RedirectResponse("/", status_code=303)


@router.post("/logout")
def logout(request: Request, _: User = Depends(require_user)):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)
