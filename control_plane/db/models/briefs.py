"""Call Briefs and their dial attempts (migration 0009, ARCHITECTURE §3.2, §4, §5.2).

Every PSTN dial is an attempt of a brief (A6). The brief is the durable intent
(who, why, when, within what limits); an attempt is one journalled try at
dialing it. The attempt row is the journal of §5.2: each external step is
persisted before and after it happens, and an attempt that reached
``sip_requested`` is "possibly dialed" and is never dialed again.

The Pydantic contract for the ``spec`` column is
:class:`core.briefs.contract.BriefCreate`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from control_plane.db.models.base import Base, TimestampMixin, WorkspaceMixin, _uuid
from core.briefs.contract import AttemptKind, AttemptState, BriefStatus


class CallBrief(Base, TimestampMixin, WorkspaceMixin):
    __tablename__ = "call_briefs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    #: Owner. NULL only for briefs migrated from pre-brief rows (0009 backfill).
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    #: user / api / system:lead_engine / tool:personal / admin.
    created_by: Mapped[str] = mapped_column(String(32), default="user", server_default="user")

    # -- classification --------------------------------------------------------
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    preset: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(
        String(16), default=BriefStatus.DRAFT, server_default=BriefStatus.DRAFT.value
    )
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: The purpose implied by kind/target at creation. The gate re-derives the
    #: *effective* purpose on every attempt (§4.2); clients never set it.
    requested_purpose: Mapped[str | None] = mapped_column(String(16))
    self_demo: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    is_series: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    parent_brief_id: Mapped[str | None] = mapped_column(String(36), index=True)
    #: Of an occurrence of a series: the time the rule gave it (``run_at`` differs once
    #: it was moved by hand), and the ``version`` of the series it was made from.
    occurrence_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    series_version: Mapped[int | None] = mapped_column(Integer)
    root_brief_id: Mapped[str | None] = mapped_column(String(36))

    # -- links -----------------------------------------------------------------
    campaign_id: Mapped[str | None] = mapped_column(
        ForeignKey("campaigns.id", ondelete="SET NULL"), index=True
    )
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id", ondelete="SET NULL"))
    contact_id: Mapped[str | None] = mapped_column(String(36), index=True)
    lead_id: Mapped[str | None] = mapped_column(ForeignKey("leads.id", ondelete="SET NULL"), index=True)

    # -- target ----------------------------------------------------------------
    target_phone: Mapped[str] = mapped_column(String(32), nullable=False)
    target_name: Mapped[str | None] = mapped_column(String(160))
    target_language: Mapped[str | None] = mapped_column(String(16))
    target_timezone: Mapped[str | None] = mapped_column(String(64))

    # -- spec and schedule -----------------------------------------------------
    #: Serialised :class:`core.briefs.contract.BriefCreate`.
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Since when the attempt that is due now has been put off by the gate. The
    #: grace period of a wake-up counts from here, not from ``next_attempt_at``.
    deferred_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Since when every try to decide it has ended in an error of ours.
    failing_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Lower is dialled first among due briefs: 50 for a call somebody just asked
    #: for, 100 for the rest. ``personal_self`` goes before all of them.
    priority: Mapped[int] = mapped_column(Integer, default=100, server_default="100")
    tz: Mapped[str | None] = mapped_column(String(64))
    #: RRULE in ``tz`` for series briefs.
    recurrence: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_max: Mapped[int] = mapped_column(Integer, default=2, server_default="2")
    attempts_made: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    # -- results ---------------------------------------------------------------
    idempotency_key: Mapped[str | None] = mapped_column(String(255))
    spec_hash: Mapped[str | None] = mapped_column(String(64))
    #: Serialised :class:`core.briefs.contract.BriefResult`.
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    outcome: Mapped[str | None] = mapped_column(String(32))
    failure_reason: Mapped[str | None] = mapped_column(String(64))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Optimistic-lock counter for PATCH.
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")

    __table_args__ = (
        UniqueConstraint("workspace_id", "idempotency_key", name="uq_brief_idempotency"),
        # The dialer's claim index (§5.2 TX1).
        Index(
            "ix_briefs_claim",
            "next_attempt_at",
            "workspace_id",
            postgresql_where=text("status = 'scheduled' AND paused_at IS NULL AND NOT is_series"),
        ),
        Index("ix_briefs_workspace_status", "workspace_id", "status"),
        Index("ix_briefs_target_phone", "target_phone"),
        Index("ix_briefs_self_demo", "workspace_id", postgresql_where=text("self_demo IS true")),
    )


class BriefAttempt(Base, TimestampMixin, WorkspaceMixin):
    """One journalled dial (§5.2). ``state`` follows :class:`AttemptState`.

    Normally an attempt of a brief. A phone-verification call is not a brief
    (§11.1 P1) but goes through the same journal, so it is an attempt with
    ``kind='verification'`` and no ``brief_id``; the CHECK keeps the two apart.
    """

    __tablename__ = "brief_attempts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    #: An :class:`core.briefs.contract.AttemptKind` value.
    kind: Mapped[str] = mapped_column(
        String(16), default=AttemptKind.BRIEF, server_default=AttemptKind.BRIEF.value
    )
    brief_id: Mapped[str | None] = mapped_column(ForeignKey("call_briefs.id", ondelete="CASCADE"))
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    call_id: Mapped[str | None] = mapped_column(ForeignKey("calls.id"), unique=True)
    #: Purpose the gate derived for *this* attempt (§4.2).
    effective_purpose: Mapped[str | None] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(
        String(16), default=AttemptState.CLAIMED, server_default=AttemptState.CLAIMED.value
    )
    lease_owner: Mapped[str | None] = mapped_column(String(64))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Nonce of the DialPermit bound to this attempt; consumed exactly once.
    permit_nonce: Mapped[str | None] = mapped_column(String(64))
    permit_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dispatch_id: Mapped[str | None] = mapped_column(String(128))
    sip_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sip_call_id: Mapped[str | None] = mapped_column(String(128))
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    call_status: Mapped[str | None] = mapped_column(String(24))
    sip_status_code: Mapped[int | None] = mapped_column(Integer)
    #: The carrier had no channel: its answer came at once and nothing rang. Such
    #: an attempt counts towards no limit.
    refused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    audit_id: Mapped[int | None] = mapped_column(BigInteger)
    error: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("brief_id", "attempt_no", name="uq_attempt_brief_no"),
        CheckConstraint(
            "(kind = 'brief' AND brief_id IS NOT NULL) "
            "OR (kind = 'verification' AND brief_id IS NULL)",
            name="ck_attempt_kind_brief",
        ),
        Index("ix_attempts_workspace_state", "workspace_id", "state"),
        Index("ix_attempts_lease", "lease_until"),
    )
