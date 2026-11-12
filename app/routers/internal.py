from fastapi import APIRouter, Depends, File, UploadFile
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.classifier.factory import get_classifier
from app.config import get_settings
from app.db import get_db
from app.mail.factory import get_gateway
from app.models import Department
from app.services import intake, outbox

router = APIRouter()
dev_router = APIRouter()


@router.get("/healthz")
def healthz(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"status": "ok"}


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
