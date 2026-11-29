import hmac

from fastapi import APIRouter, Depends, File, Header, HTTPException, UploadFile
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.classifier.factory import get_classifier
from app.config import get_settings
from app.db import get_db
from app.mail.factory import get_gateway
from app.models import Department
from app.scheduler import last_success, run_tick
from app.services import intake, outbox

router = APIRouter()
dev_router = APIRouter()


@router.get("/healthz")
def healthz(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    last = last_success()
    return {
        "status": "ok",
        # in-process memory: null means "unknown since restart"
        "last_poll_ok": last["poll"].isoformat() if last["poll"] else None,
        "last_escalate_ok": last["escalate"].isoformat() if last["escalate"] else None,
    }


@router.post("/internal/tick")
def tick(x_tick_token: str | None = Header(None)):
    """Run poll + escalate now. Called by cron-job.org every 5 minutes (also keeps the free instance awake)."""
    expected = get_settings().INTERNAL_TICK_TOKEN.get_secret_value()
    supplied = x_tick_token or ""
    if not expected or not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid tick token")
    return {job: run_tick(job) for job in ("poll", "escalate")}


@dev_router.post("/dev/ingest")
async def dev_ingest(file: UploadFile = File(...), db: Session = Depends(get_db)):
    """Dev only: run an uploaded .eml through the normal intake pipeline."""
    settings = get_settings()
    gateway = get_gateway(settings)
    raw = await file.read()
    res = intake.process_inbound(db, raw, get_classifier(settings), gateway)
    outbox.send_pending(db, gateway)
    t = res.ticket
    dept = None
    if t and t.department_id:
        dept = db.get(Department, t.department_id).code
    return {
        "action": res.action,
        "reason": res.reason,
        "ticket": t.number if t else None,
        "department": dept if t and dept else ("TRIAGE" if t else None),
        "priority": t.priority if t else None,
        "confidence": t.classifier_confidence if t else None,
    }
