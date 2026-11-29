"""v2 phase A: outbox dedupe/backoff, failed_jobs, admin_alerts, triage_logs

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-29

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

import app.db

revision: str = "0002"
down_revision: Union[str, Sequence[str], None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_KINDS = ("new_request", "requester_reply", "auto_reply", "status_update", "agent_reply", "escalation", "ignored")
NEW_KINDS = OLD_KINDS + ("sla_reminder", "alert")
OLD_STATUSES = ("processed", "ignored", "queued", "sent", "logged", "failed")
NEW_STATUSES = ("processed", "ignored", "queued", "sending", "sent", "logged", "failed")


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN ({','.join(repr(v) for v in values)})"


def upgrade() -> None:
    with op.batch_alter_table("email_log", schema=None) as batch_op:
        batch_op.add_column(sa.Column("dedupe_key", sa.String(length=120), nullable=True))
        batch_op.add_column(sa.Column("next_attempt_at", app.db.UTCDateTime(), nullable=True))
        batch_op.add_column(sa.Column("last_attempt_at", app.db.UTCDateTime(), nullable=True))
        batch_op.create_unique_constraint("uq_email_dedupe_key", ["dedupe_key"])
        batch_op.drop_constraint("ck_email_status", type_="check")
        batch_op.drop_constraint("ck_email_kind", type_="check")
        batch_op.create_check_constraint("ck_email_status", _in("status", NEW_STATUSES))
        batch_op.create_check_constraint("ck_email_kind", _in("kind", NEW_KINDS))

    with op.batch_alter_table("tickets", schema=None) as batch_op:
        batch_op.add_column(sa.Column("sla_reminder_sent_at", app.db.UTCDateTime(), nullable=True))

    op.create_table(
        "failed_jobs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("fingerprint", sa.String(length=160), nullable=False),
        sa.Column("job", sa.String(length=10), nullable=False),
        sa.Column("ref", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("error_type", sa.String(length=100), nullable=False),
        sa.Column("error", sa.Text(), nullable=False),
        sa.Column("first_failed_at", app.db.UTCDateTime(), nullable=False),
        sa.Column("last_failed_at", app.db.UTCDateTime(), nullable=False),
        sa.Column("resolved_at", app.db.UTCDateTime(), nullable=True),
        sa.Column("resolved_by_user_id", sa.Integer(), nullable=True),
        sa.CheckConstraint("job IN ('intake','poll','escalate')", name="ck_failed_jobs_job"),
        sa.CheckConstraint("status IN ('open','resolved','dismissed')", name="ck_failed_jobs_status"),
        sa.ForeignKeyConstraint(["resolved_by_user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("fingerprint"),
    )
    with op.batch_alter_table("failed_jobs", schema=None) as batch_op:
        batch_op.create_index("ix_failed_jobs_status", ["status", "job"], unique=False)

    op.create_table(
        "admin_alerts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("key", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("message", sa.String(length=300), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("first_seen_at", app.db.UTCDateTime(), nullable=False),
        sa.Column("last_seen_at", app.db.UTCDateTime(), nullable=False),
        sa.Column("last_emailed_at", app.db.UTCDateTime(), nullable=True),
        sa.Column("resolved_at", app.db.UTCDateTime(), nullable=True),
        sa.Column("resolved_by_user_id", sa.Integer(), nullable=True),
        sa.CheckConstraint("status IN ('open','resolved')", name="ck_admin_alerts_status"),
        sa.ForeignKeyConstraint(["resolved_by_user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("key"),
    )

    op.create_table(
        "triage_logs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("ticket_id", sa.Integer(), nullable=True),
        sa.Column("created_at", app.db.UTCDateTime(), nullable=False),
        sa.Column("source", sa.String(length=10), nullable=False),
        sa.Column("model", sa.String(length=60), nullable=True),
        sa.Column("prompt_version", sa.String(length=20), nullable=False),
        sa.Column("prompt_hash", sa.String(length=16), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("input_chars", sa.Integer(), nullable=False),
        sa.Column("parsed_ok", sa.Boolean(), nullable=False),
        sa.Column("stop_reason", sa.String(length=20), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.Column("error", sa.String(length=500), nullable=True),
        sa.Column("raw_response", sa.Text(), nullable=True),
        sa.Column("final_department", sa.String(length=10), nullable=True),
        sa.Column("final_confidence", sa.Float(), nullable=True),
        sa.Column("needs_triage", sa.Boolean(), nullable=False),
        sa.CheckConstraint("source IN ('llm','keyword','fallback')", name="ck_triage_logs_source"),
        sa.ForeignKeyConstraint(["ticket_id"], ["tickets.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("triage_logs", schema=None) as batch_op:
        batch_op.create_index("ix_triage_logs_ticket", ["ticket_id"], unique=False)
        batch_op.create_index("ix_triage_logs_created", ["created_at"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("triage_logs", schema=None) as batch_op:
        batch_op.drop_index("ix_triage_logs_created")
        batch_op.drop_index("ix_triage_logs_ticket")
    op.drop_table("triage_logs")
    op.drop_table("admin_alerts")
    with op.batch_alter_table("failed_jobs", schema=None) as batch_op:
        batch_op.drop_index("ix_failed_jobs_status")
    op.drop_table("failed_jobs")

    with op.batch_alter_table("tickets", schema=None) as batch_op:
        batch_op.drop_column("sla_reminder_sent_at")

    # Rows written by the new code could violate the old CHECKs: normalise them first.
    op.execute("UPDATE email_log SET status = 'queued' WHERE status = 'sending'")
    op.execute("DELETE FROM email_log WHERE kind IN ('sla_reminder', 'alert')")
    with op.batch_alter_table("email_log", schema=None) as batch_op:
        batch_op.drop_constraint("ck_email_status", type_="check")
        batch_op.drop_constraint("ck_email_kind", type_="check")
        batch_op.create_check_constraint("ck_email_status", _in("status", OLD_STATUSES))
        batch_op.create_check_constraint("ck_email_kind", _in("kind", OLD_KINDS))
        batch_op.drop_constraint("uq_email_dedupe_key", type_="unique")
        batch_op.drop_column("last_attempt_at")
        batch_op.drop_column("next_attempt_at")
        batch_op.drop_column("dedupe_key")
