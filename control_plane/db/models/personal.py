"""Voxa Personal tables (migration 0013, ARCHITECTURE §3.2 "Personal", §11.1).

* ``user_profile`` - one per user (and per workspace): preferences, PIN hash
  (argon2id, 6-8 digits), Telegram link, notification and wake-up settings.
* ``pin_attempts`` - DTMF PIN tries per (user, caller number), for backoff
  and the daily hard stop (finding 8). Written only by the internal PIN
  endpoint in system scope, so it carries no ``workspace_id``.
* ``user_phones`` - the user's phones; only *verified* numbers are "self".
  A number can be verified by one user at a time (partial unique index); the
  72 h cooling-off takeover rules live in the service layer.
* ``notes`` (FTS + 384-d embedding), ``tasks``, ``deferred_batches`` and
  ``deferred_task_runs`` (P4).
"""

from __future__ import annotations

from datetime import datetime, time
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Time,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from control_plane.db.models.base import (
    Base,
    PlatformMixin,
    TimestampMixin,
    Vector,
    WorkspaceMixin,
    _now,
    _uuid,
)

#: multilingual-e5-small (ARCHITECTURE §19 decision 9).
EMBEDDING_DIM = 384


class UserProfile(Base, TimestampMixin, WorkspaceMixin):
    __tablename__ = "user_profile"

    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    #: One profile per workspace (one workspace per user).
    workspace_id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    display_name: Mapped[str | None] = mapped_column(String(160))
    timezone: Mapped[str | None] = mapped_column(String(64))
    language: Mapped[str | None] = mapped_column(String(16))
    voice_id: Mapped[str | None] = mapped_column(String(64))
    greeting_style: Mapped[str | None] = mapped_column(String(32))
    quiet_hours_start: Mapped[time | None] = mapped_column(Time)
    quiet_hours_end: Mapped[time | None] = mapped_column(Time)
    #: argon2id hash of a 6-8 digit PIN. Never the digits.
    pin_hash: Mapped[str | None] = mapped_column(String(255))
    require_pin_inbound: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    personal_agent_id: Mapped[str | None] = mapped_column(String(36))
    #: The business agent that answers the user's own calls to the shared number (§10).
    #: Null, or one that is gone: their assistant.
    inbound_agent_id: Mapped[str | None] = mapped_column(String(36))
    telegram_chat_id: Mapped[str | None] = mapped_column(String(64))
    telegram_link_code_hash: Mapped[str | None] = mapped_column(String(64))
    notify_email: Mapped[str | None] = mapped_column(String(320))
    notify_prefs: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    #: ``personal.daily.DailyCalls``. Empty: both calls are off.
    daily_calls: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    morning_report_at: Mapped[time | None] = mapped_column(Time)
    wakeup_retry_every_min: Mapped[int] = mapped_column(Integer, default=5, server_default="5")
    wakeup_max_attempts: Mapped[int] = mapped_column(Integer, default=3, server_default="3")
    escalation_phone_id: Mapped[str | None] = mapped_column(String(36))


class PinAttempt(Base, PlatformMixin):
    __tablename__ = "pin_attempts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    caller_e164: Mapped[str] = mapped_column(String(32), nullable=False)
    call_id: Mapped[str | None] = mapped_column(String(36))
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (Index("ix_pin_attempts_user_caller_at", "user_id", "caller_e164", "at"),)


class UserPhone(Base, TimestampMixin, WorkspaceMixin):
    __tablename__ = "user_phones"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    e164: Mapped[str] = mapped_column(String(32), nullable=False)
    label: Mapped[str] = mapped_column(String(64), default="", server_default="")
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Cooling-off end for a takeover claim (§11.1 P1). Not "self" until then.
    pending_claim_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    code_hash: Mapped[str | None] = mapped_column(String(255))
    code_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    code_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    __table_args__ = (
        Index(
            "uq_user_phones_verified_e164",
            "e164",
            unique=True,
            postgresql_where=text("verified_at IS NOT NULL"),
        ),
        Index("ix_user_phones_e164", "e164"),
    )


class Note(Base, TimestampMixin, WorkspaceMixin):
    __tablename__ = "notes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    title: Mapped[str | None] = mapped_column(String(255))
    body: Mapped[str] = mapped_column(Text, nullable=False)
    #: call / dashboard / telegram.
    source: Mapped[str] = mapped_column(String(16), default="dashboard", server_default="dashboard")
    call_id: Mapped[str | None] = mapped_column(String(36))
    tags: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    tsv: Mapped[Any] = mapped_column(
        TSVECTOR,
        Computed(
            "to_tsvector('simple'::regconfig, coalesce(title, '') || ' ' || body)",
            persisted=True,
        ),
    )
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM))
    embedded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index("ix_notes_workspace_user", "workspace_id", "user_id", "created_at"),
        Index("ix_notes_tsv", "tsv", postgresql_using="gin"),
        Index(
            "ix_notes_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )


class Task(Base, TimestampMixin, WorkspaceMixin):
    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    #: open / done / cancelled.
    status: Mapped[str] = mapped_column(String(16), default="open", server_default="open")
    priority: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: The reminder brief created for this task, if any.
    remind_brief_id: Mapped[str | None] = mapped_column(String(36))
    source: Mapped[str] = mapped_column(String(16), default="dashboard", server_default="dashboard")
    call_id: Mapped[str | None] = mapped_column(String(36))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_tasks_workspace_user_status", "workspace_id", "user_id", "status"),)


class DeferredBatch(Base, TimestampMixin, WorkspaceMixin):
    """A set of instructions given on a call to run overnight (P4)."""

    __tablename__ = "deferred_batches"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    call_id: Mapped[str | None] = mapped_column(String(36))
    #: draft (the user still has to say what is allowed) / pending / running / done.
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    instructions: Mapped[str] = mapped_column(Text, nullable=False)
    #: Caller quotes authorising sends, verified against the transcript.
    authorization_quotes: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    plan: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    report: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    report_ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: call / dashboard.
    source: Mapped[str] = mapped_column(String(16), default="call", server_default="call")
    start_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: When the report goes out, and the last moment anything runs by itself.
    report_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stop_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DeferredTaskRun(Base, WorkspaceMixin):
    """One item of the list. Its id is the ``run_id`` of the tool audit."""

    __tablename__ = "deferred_task_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    batch_id: Mapped[str] = mapped_column(
        ForeignKey("deferred_batches.id", ondelete="CASCADE"), nullable=False, index=True
    )
    step_no: Mapped[int] = mapped_column(Integer, nullable=False)
    #: The user's words.
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    task_id: Mapped[str | None] = mapped_column(String(36))
    #: The user's words that let it act by itself, as they said them.
    permission: Mapped[str | None] = mapped_column(Text)
    #: ``{"tool": ..., "args": {...}}``: exactly what it would do.
    action: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    #: ``action`` as a sentence, which is what the user heard or read.
    readback: Mapped[str | None] = mapped_column(Text)
    #: The user said yes to ``readback``. Cleared whenever ``action`` changes.
    allowed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: The yes was used. Committed before the provider is contacted, so it is used once.
    spent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: pending / running / done / needs_input / failed / skipped.
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    tool_calls: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default="[]")
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: A code of ``personal.overnight.service.Why``.
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
