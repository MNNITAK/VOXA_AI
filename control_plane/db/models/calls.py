"""Call records."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from control_plane.db.models.base import Base, TimestampMixin, WorkspaceMixin, _uuid
from core.config.enums import (
    CallDirection,
    CallOutcome,
    CallStatus,
    FinalSource,
    Principal,
    Sentiment,
)

if TYPE_CHECKING:
    from control_plane.db.models.campaigns import Campaign
    from control_plane.db.models.core import Agent


# --------------------------------------------------------------------------- #
#  Calls
# --------------------------------------------------------------------------- #


class Call(Base, TimestampMixin, WorkspaceMixin):
    __tablename__ = "calls"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id"))
    campaign_id: Mapped[str | None] = mapped_column(ForeignKey("campaigns.id"))
    #: The person on the other end. Resolved from the dialled number on
    #: outbound and from caller ID on inbound, so a call always has a subject.
    contact_id: Mapped[str | None] = mapped_column(String(36), index=True)

    direction: Mapped[str] = mapped_column(String(16), default=CallDirection.OUTBOUND)
    status: Mapped[str] = mapped_column(String(24), default=CallStatus.QUEUED)
    phone_number: Mapped[str | None] = mapped_column(String(32))
    #: Media-transport room, used to attach the live monitor.
    room_name: Mapped[str | None] = mapped_column(String(128))

    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_s: Mapped[float] = mapped_column(Float, default=0.0)

    # -- results -----------------------------------------------------------
    transcript: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    #: Full event timeline, replayed in the call-detail view.
    events: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    summary: Mapped[str | None] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(String(32), default=CallOutcome.UNKNOWN)
    sentiment: Mapped[str] = mapped_column(String(16), default=Sentiment.NEUTRAL)
    #: Structured data pulled out of the conversation (name, email, …).
    extracted: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    recording_path: Mapped[str | None] = mapped_column(String(512))
    error: Mapped[str | None] = mapped_column(Text)

    # -- telemetry ---------------------------------------------------------
    metrics: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    cost_total: Mapped[float] = mapped_column(Float, default=0.0)
    cost_breakdown: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    avg_latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    turns: Mapped[int] = mapped_column(Integer, default=0)
    interruptions: Mapped[int] = mapped_column(Integer, default=0)
    #: Providers actually used, e.g. ``{"stt": "deepgram", "llm": "openai"}``.
    providers_used: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    language: Mapped[str | None] = mapped_column(String(16))

    # -- launcher inputs ---------------------------------------------------
    variables: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    call_metadata: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    attempt: Mapped[int] = mapped_column(Integer, default=1)

    # -- briefs, principal and lifecycle (0007) ----------------------------
    #: The Call Brief and attempt that placed this call (A6). NULL for inbound,
    #: web and pre-brief calls.
    brief_id: Mapped[str | None] = mapped_column(String(36), index=True)
    attempt_id: Mapped[str | None] = mapped_column(String(36))
    principal: Mapped[str] = mapped_column(
        String(16), default=Principal.UNKNOWN, server_default=Principal.UNKNOWN.value
    )
    principal_user_id: Mapped[str | None] = mapped_column(String(36))
    pin_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: sha256 of the per-call token minted at dispatch (§4.4). Never the token.
    call_token_hash: Mapped[str | None] = mapped_column(String(64))
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: none / reconciled / reported; upgrades one way only (§5.7).
    final_source: Mapped[str] = mapped_column(
        String(16), default=FinalSource.NONE, server_default=FinalSource.NONE.value
    )
    finalised_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    analysis_rev: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    analysis_status: Mapped[str | None] = mapped_column(String(16))
    ended_reason: Mapped[str | None] = mapped_column(String(64))
    sip_status_code: Mapped[int | None] = mapped_column(Integer)
    #: Verification calls: transcript replaced, no monitor events (§11.1 P1).
    redacted: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    agent: Mapped["Agent | None"] = relationship(back_populates="calls")
    campaign: Mapped["Campaign | None"] = relationship(back_populates="calls")

    __table_args__ = (
        Index("ix_calls_status", "status"),
        Index("ix_calls_started", "started_at"),
        Index("ix_calls_agent", "agent_id"),
        Index("ix_calls_campaign", "campaign_id"),
        Index("ix_calls_workspace_created", "workspace_id", "created_at"),
        # Everything the owner's dashboard needs of a call (B5), without its wide row.
        Index(
            "ix_calls_business", "workspace_id", "created_at",
            postgresql_include=[
                "direction", "status", "outcome", "answered_at", "language", "duration_s", "cost_total",
                "principal", "redacted", "agent_id", "brief_id",
            ],
        ),
        Index("ix_calls_phone_created", "phone_number", "created_at"),
        Index(
            "ix_calls_analysis_pending", "finalised_at", postgresql_where=text("analysis_status = 'pending'")
        ),
    )
