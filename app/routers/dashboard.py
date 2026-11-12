from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import Department, User
from app.security import require_user
from app.services import stats
from app.templating import render

router = APIRouter()


@router.get("/")
def dashboard(
    request: Request,
    dept: str | None = None,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    # only admins get the department switcher; for others scope already limits the data
    data = stats.dashboard_counts(db, user, dept if user.role == "admin" else None)
    departments = db.scalars(select(Department).order_by(Department.code)).all() if user.role == "admin" else []
    return render(request, "dashboard.html", {"stats": data, "departments": departments}, user=user)
