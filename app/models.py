from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, deferred, mapped_column, relationship

from app.db import Base, UTCDateTime, utcnow

USER_ROLES = ("agent", "lead", "admin")
TICKET_STATUSES = ("triage", "open", "in_progress", "waiting", "resolved", "closed")
PRIORITIES = ("low", "medium", "high", "urgent")
CLASSIFIER_SOURCES = ("llm", "keyword", "manual")
HISTORY_EVENTS = (
    "created", "status_change", "assignment", "department_change",
    "priority_change", "escalation", "note",
)
EMAIL_DIRECTIONS = ("inbound", "outbound")
EMAIL_KINDS = (
    "new_request", "requester_reply", "auto_reply", "status_update",
    "agent_reply", "escalation", "ignored", "sla_reminder", "alert",
)
EMAIL_STATUSES = ("processed", "ignored", "queued", "sending", "sent", "logged", "failed")
FAILED_JOB_KINDS = ("intake", "poll", "escalate")
FAILED_JOB_STATUSES = ("open", "resolved", "dismissed")
ALERT_STATUSES = ("open", "resolved")
TRIAGE_SOURCES = ("llm", "keyword", "fallback")


def _in(col: str, values: tuple[str, ...], name: str) -> CheckConstraint:
    vals = ",".join(f"'{v}'" for v in values)
    return CheckConstraint(f"{col} IN ({vals})", name=name)


class Department(Base):
    __tablename__ = "departments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(10), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    lead_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", use_alter=True, name="fk_departments_lead_user_id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        _in("role", USER_ROLES, "ck_users_role"),
        Index("ix_users_department", "department_id", "is_active"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(10), nullable=False)
    department_id: Mapped[int | None] = mapped_column(ForeignKey("departments.id"), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)


class TicketCounter(Base):
    __tablename__ = "ticket_counters"

    year: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    last_value: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class Ticket(Base):
    __tablename__ = "tickets"
    __table_args__ = (
        _in("status", TICKET_STATUSES, "ck_tickets_status"),
        _in("priority", PRIORITIES, "ck_tickets_priority"),
        _in("classifier_source", CLASSIFIER_SOURCES, "ck_tickets_classifier_source"),
        Index("ix_tickets_queue", "department_id", "status", "priority"),
        Index("ix_tickets_assignee", "assignee_id", "status"),
        Index("ix_tickets_requester", "requester_email"),
        Index("ix_tickets_thread", "gmail_thread_id"),
        Index("ix_tickets_escalation", "status", "priority", "escalation_level"),
        Index("ix_tickets_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    number: Mapped[str] = mapped_column(String(20), unique=True, nullable=False)
    subject: Mapped[str] = mapped_column(String(300), nullable=False)
    body_text: Mapped[str] = mapped_column(Text, nullable=False)
    requester_email: Mapped[str] = mapped_column(String(255), nullable=False)
    requester_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    department_id: Mapped[int | None] = mapped_column(ForeignKey("departments.id"), nullable=True)
    assignee_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(15), nullable=False)
    priority: Mapped[str] = mapped_column(String(10), nullable=False)
    summary: Mapped[str | None] = mapped_column(String(200), nullable=True)
    classifier_source: Mapped[str] = mapped_column(String(10), nullable=False)
    classifier_model: Mapped[str | None] = mapped_column(String(60), nullable=True)
    classifier_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    classifier_reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)
    classifier_raw: Mapped[str | None] = mapped_column(Text, nullable=True)
    predicted_department_code: Mapped[str | None] = mapped_column(String(10), nullable=True)
    predicted_priority: Mapped[str | None] = mapped_column(String(10), nullable=True)
    classification_overridden: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    gmail_thread_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    first_response_due_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=True)
    sla_due_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=True)
    first_responded_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=True)
    last_agent_activity_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=True)
    last_requester_activity_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=True)
    escalation_level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_escalated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=True)
    sla_breached: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    sla_reminder_sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    resolved_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=True)
    closed_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow, onupdate=utcnow)

    department = relationship("Department", foreign_keys=[department_id])
    assignee = relationship("User", foreign_keys=[assignee_id])


class TicketStatusHistory(Base):
    __tablename__ = "ticket_status_history"
    __table_args__ = (
        _in("event_type", HISTORY_EVENTS, "ck_history_event_type"),
        Index("ix_history_ticket", "ticket_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False)
    event_type: Mapped[str] = mapped_column(String(20), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(15), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(15), nullable=True)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    actor_label: Mapped[str] = mapped_column(String(60), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)


class EmailLog(Base):
    __tablename__ = "email_log"
    __table_args__ = (
        _in("direction", EMAIL_DIRECTIONS, "ck_email_direction"),
        _in("kind", EMAIL_KINDS, "ck_email_kind"),
        _in("status", EMAIL_STATUSES, "ck_email_status"),
        UniqueConstraint("direction", "message_id", name="uq_email_direction_message_id"),
        UniqueConstraint("direction", "gmail_id", name="uq_email_direction_gmail_id"),
        UniqueConstraint("dedupe_key", name="uq_email_dedupe_key"),
        Index("ix_email_ticket", "ticket_id", "created_at"),
        Index("ix_email_outbox", "direction", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("tickets.id", ondelete="SET NULL"), nullable=True)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    in_reply_to: Mapped[str | None] = mapped_column(String(255), nullable=True)
    references_hdr: Mapped[str | None] = mapped_column(Text, nullable=True)
    gmail_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    gmail_thread_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    from_addr: Mapped[str] = mapped_column(String(255), nullable=False)
    to_addr: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(300), nullable=False)
    body_text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=True)
    dedupe_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class Attachment(Base):
    __tablename__ = "attachments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email_log_id: Mapped[int] = mapped_column(ForeignKey("email_log.id", ondelete="CASCADE"), nullable=False)
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), nullable=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    stored: Mapped[bool] = mapped_column(Boolean, nullable=False)
    data = deferred(mapped_column(LargeBinary, nullable=True))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)


class FailedJob(Base):
    __tablename__ = "failed_jobs"
    __table_args__ = (
        _in("job", FAILED_JOB_KINDS, "ck_failed_jobs_job"),
        _in("status", FAILED_JOB_STATUSES, "ck_failed_jobs_status"),
        Index("ix_failed_jobs_status", "status", "job"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(160), unique=True, nullable=False)
    job: Mapped[str] = mapped_column(String(10), nullable=False)
    ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(10), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    error_type: Mapped[str] = mapped_column(String(100), nullable=False)
    error: Mapped[str] = mapped_column(Text, nullable=False)
    first_failed_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    last_failed_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    resolved_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class AdminAlert(Base):
    __tablename__ = "admin_alerts"
    __table_args__ = (_in("status", ALERT_STATUSES, "ck_admin_alerts_status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(40), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False)
    message: Mapped[str] = mapped_column(String(300), nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    last_emailed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    resolved_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class TriageLog(Base):
    __tablename__ = "triage_logs"
    __table_args__ = (
        _in("source", TRIAGE_SOURCES, "ck_triage_logs_source"),
        Index("ix_triage_logs_ticket", "ticket_id"),
        Index("ix_triage_logs_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("tickets.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    source: Mapped[str] = mapped_column(String(10), nullable=False)
    model: Mapped[str | None] = mapped_column(String(60), nullable=True)
    prompt_version: Mapped[str] = mapped_column(String(20), nullable=False)
    prompt_hash: Mapped[str] = mapped_column(String(16), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    input_chars: Mapped[int] = mapped_column(Integer, nullable=False)
    parsed_ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    stop_reason: Mapped[str | None] = mapped_column(String(20), nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    raw_response: Mapped[str | None] = mapped_column(Text, nullable=True)
    final_department: Mapped[str | None] = mapped_column(String(10), nullable=True)
    final_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    needs_triage: Mapped[bool] = mapped_column(Boolean, nullable=False)

