"""Compliance tables (migration 0010, ARCHITECTURE §3.2, §6).

* ``compliance_audit`` - one row per gate decision (dial, transfer,
  verification). Append-only: the runtime role has only INSERT/SELECT.
* ``platform_dnc`` - platform-wide do-not-call, written only after a
  *confirmed* opt-out, an admin action or an NCPR import (finding 21).
* ``dnc_entries`` - a workspace's own suppression list (unconfirmed opt-outs,
  manual, import).
* ``dnd_registry`` - the TRAI NCPR/DND scrub data (finding 22).
* ``consent_records`` - append-only consent evidence (disclosure delivered,
  marketing withdrawn/granted, …).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    DateTime,
    Index,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from control_plane.db.models.base import (
    Base,
    PlatformMixin,
    TimestampMixin,
    WorkspaceMixin,
    _now,
    _uuid,
)


class ComplianceAudit(Base, WorkspaceMixin):
    """Append-only (grant-enforced). Every decision of ``can_dial`` / ``can_transfer``."""

    __tablename__ = "compliance_audit"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    brief_id: Mapped[str | None] = mapped_column(String(36), index=True)
    attempt_id: Mapped[str | None] = mapped_column(String(36))
    call_id: Mapped[str | None] = mapped_column(String(36), index=True)
    phone: Mapped[str] = mapped_column(String(32), nullable=False)
    purpose: Mapped[str | None] = mapped_column(String(16))
    #: dial / transfer / verification.
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    #: allow / defer / block.
    verdict: Mapped[str] = mapped_column(String(8), nullable=False)
    exempt: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    reason_codes: Mapped[list[str]] = mapped_column(
        ARRAY(String(48)), default=list, server_default="{}"
    )
    #: Every check in order with its inputs and result (§6.2).
    checks: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default="[]")
    #: user:<id> / system:<reason> / admin:<id>.
    actor: Mapped[str] = mapped_column(String(80), nullable=False)
    gate_version: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (
        Index("ix_audit_workspace_occurred", "workspace_id", "occurred_at"),
        Index("ix_audit_phone_occurred", "phone", "occurred_at"),
    )


class PlatformDnc(Base, PlatformMixin):
    __tablename__ = "platform_dnc"

    phone: Mapped[str] = mapped_column(String(32), primary_key=True)
    #: opt_out_confirmed / admin / ncpr.
    source: Mapped[str] = mapped_column(String(24), nullable=False)
    call_id: Mapped[str | None] = mapped_column(String(36))
    workspace_id_origin: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cleared_reason: Mapped[str | None] = mapped_column(Text)


class DncEntry(Base, TimestampMixin, WorkspaceMixin):
    __tablename__ = "dnc_entries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    phone: Mapped[str] = mapped_column(String(32), nullable=False)
    #: opt_out_unconfirmed / opt_out_confirmed / manual / import.
    source: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    call_id: Mapped[str | None] = mapped_column(String(36))

    __table_args__ = (UniqueConstraint("workspace_id", "phone", name="uq_dnc_workspace_phone"),)


class DndRegistry(Base, PlatformMixin):
    __tablename__ = "dnd_registry"

    phone: Mapped[str] = mapped_column(String(32), primary_key=True)
    #: ``fully_blocked`` or ``partial:<categories>``.
    preference: Mapped[str] = mapped_column(String(64), nullable=False)
    #: ``ncpr_file:<date>`` or ``seed_test``.
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ConsentRecord(Base, WorkspaceMixin):
    """Append-only (grant-enforced)."""

    __tablename__ = "consent_records"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    phone: Mapped[str] = mapped_column(String(32), nullable=False)
    contact_id: Mapped[str | None] = mapped_column(String(36))
    #: recording / ai_disclosure / marketing / personal_self.
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    #: notified / not_delivered / granted / withdrawn.
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    #: spoken / dashboard / import / …
    method: Mapped[str | None] = mapped_column(String(32))
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (Index("ix_consent_workspace_phone", "workspace_id", "phone", "kind"),)
