"""Campaigns and their dial lists."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from control_plane.db.models.base import Base, TimestampMixin, WorkspaceMixin, _uuid
from core.config.enums import CallStatus, CampaignKind, CampaignStatus

if TYPE_CHECKING:
    from control_plane.db.models.calls import Call


# --------------------------------------------------------------------------- #
#  Campaigns
# --------------------------------------------------------------------------- #


class Campaign(Base, TimestampMixin, WorkspaceMixin):
    __tablename__ = "campaigns"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default=CampaignStatus.DRAFT)

    #: Concurrent live calls this campaign may hold.
    concurrency: Mapped[int] = mapped_column(Integer, default=3)
    max_attempts: Mapped[int] = mapped_column(Integer, default=2)
    retry_delay_minutes: Mapped[int] = mapped_column(Integer, default=30)
    #: Local-time window during which dialling is permitted, e.g. "09:00-18:00".
    calling_window: Mapped[str | None] = mapped_column(String(32))
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Per-call overrides applied to the agent config.
    overrides: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    #: campaign (CSV dial list) or intent_batch (B6 scheduled-intent briefs).
    kind: Mapped[str] = mapped_column(
        String(16), default=CampaignKind.CAMPAIGN, server_default=CampaignKind.CAMPAIGN.value
    )
    #: Brief fields applied to every brief the campaign materialises.
    brief_template: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    total_contacts: Mapped[int] = mapped_column(Integer, default=0)
    completed_contacts: Mapped[int] = mapped_column(Integer, default=0)

    calls: Mapped[list["Call"]] = relationship(back_populates="campaign")
    contacts: Mapped[list["CampaignContact"]] = relationship(
        back_populates="campaign", cascade="all, delete-orphan"
    )


class CampaignContact(Base, TimestampMixin, WorkspaceMixin):
    """One row of an uploaded CSV / contact list.

    Deliberately still its own table rather than a many-to-many on
    :class:`Contact`: attempt counts and retry timing belong to *this dial
    list*, not to the person. The person's durable record is the contact.
    """

    __tablename__ = "campaign_contacts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    campaign_id: Mapped[str] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    #: The person this row dials. Populated on upload.
    contact_id: Mapped[str | None] = mapped_column(String(36), index=True)
    phone_number: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str | None] = mapped_column(String(160))
    #: Template variables substituted into the prompt for this contact.
    variables: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    status: Mapped[str] = mapped_column(String(24), default=CallStatus.QUEUED)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_call_id: Mapped[str | None] = mapped_column(String(36))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    campaign: Mapped["Campaign"] = relationship(back_populates="contacts")

    __table_args__ = (
        Index("ix_contacts_campaign_status", "campaign_id", "status"),
        Index("ix_contacts_next_attempt", "next_attempt_at"),
    )
