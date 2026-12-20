"""Job queue and platform plumbing (migration 0008).

The ``scheduler`` process (ARCHITECTURE §5) claims jobs with
``FOR UPDATE SKIP LOCKED`` under 60 s leases, and every handler re-enters the
scope of the row it processes. ``rate_limits`` and ``system_flags`` are
platform tables: fixed-window counters and global switches (kill switch,
dialing pause).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from control_plane.db.models.base import Base, OptionalWorkspaceMixin, PlatformMixin, _now
from core.config.enums import JobStatus


class Job(Base, OptionalWorkspaceMixin):
    """One unit of background work.

    A *system* table: ``workspace_id`` is nullable (platform jobs have none)
    and is the scope the handler re-enters, hence ``OptionalWorkspaceMixin``. ``idempotency_key`` makes enqueueing safe to repeat
    (e.g. ``analyze:{call_id}:{rev}``, ``oc:{brief}:{i}``). It is unique across
    all workspaces, so wrap it in ``tenancy.queries.tenant_key()``; the guard
    refuses a bare one in a tenant scope.
    """

    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    priority: Mapped[int] = mapped_column(Integer, default=100, server_default="100")
    status: Mapped[str] = mapped_column(
        String(16), default=JobStatus.QUEUED, server_default=JobStatus.QUEUED.value
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, default=5, server_default="5")
    lease_owner: Mapped[str | None] = mapped_column(String(64))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str | None] = mapped_column(String(255), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index(
            "ix_jobs_queued",
            "priority",
            "run_at",
            postgresql_where=text("status = 'queued'"),
        ),
        Index("ix_jobs_running_lease", "lease_until", postgresql_where=text("status = 'running'")),
        Index("ix_jobs_finished", "finished_at", postgresql_where=text("finished_at IS NOT NULL")),
        Index("ix_jobs_workspace_kind", "workspace_id", "kind"),
    )


class RateLimit(Base, PlatformMixin):
    """Postgres fixed-window counter (§6.7). Key e.g. ``webcall:{ws}`` or ``ip:{addr}``."""

    __tablename__ = "rate_limits"

    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class SystemFlag(Base, PlatformMixin):
    """Global switches: ``dialing_paused``, pool overrides, … (admin-only writes)."""

    __tablename__ = "system_flags"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )
