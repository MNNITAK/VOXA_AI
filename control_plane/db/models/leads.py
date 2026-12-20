"""Leads, their score history, follow-ups and rules (migration 0017, §11.2 B3, B4)."""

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

from control_plane.db.models.base import Base, TimestampMixin, WorkspaceMixin, _now, _uuid
from core.config.enums import FollowUpState, FollowUpStatus, LeadStage


class Lead(Base, TimestampMixin, WorkspaceMixin):
    """What a business knows about selling to one contact.

    The person is the :class:`Contact`; a lead never copies their name or number.
    ``lead.rescore`` and ``followup.evaluate`` lock this row first.
    """

    __tablename__ = "leads"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    contact_id: Mapped[str] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"), nullable=False)
    #: The agent of the latest business call.
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id", ondelete="SET NULL"), index=True)
    #: Who looks after it. Today always the workspace's owner.
    assigned_user_id: Mapped[str | None] = mapped_column(String(36))
    #: From a self-demo: left out of boards and analytics unless asked for.
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    stage: Mapped[str] = mapped_column(String(16), default=LeadStage.NEW, server_default=LeadStage.NEW.value)
    #: call / import / manual / migration.
    source: Mapped[str] = mapped_column(String(32), default="call", server_default="call")
    tags: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    notes: Mapped[str] = mapped_column(Text, default="", server_default="")
    lost_reason: Mapped[str | None] = mapped_column(String(255))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # -- latest score; the rest is in lead_score_history ------------------------
    score: Mapped[int | None] = mapped_column(Integer)
    #: hot / warm / cold (:class:`core.config.enums.LeadTemperature`).
    temperature: Mapped[str | None] = mapped_column(String(8))
    why: Mapped[str | None] = mapped_column(Text)
    next_action: Mapped[str | None] = mapped_column(Text)
    #: Serialised :class:`control_plane.leads.schemas.LeadSignals`.
    signals: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    scored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # -- interactions -----------------------------------------------------------
    last_call_id: Mapped[str | None] = mapped_column(String(36))
    last_interaction_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    interactions: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    no_answer_streak: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    # -- follow-up (B4) ---------------------------------------------------------
    followup_state: Mapped[str] = mapped_column(
        String(16), default=FollowUpState.ACTIVE, server_default=FollowUpState.ACTIVE.value
    )
    followup_step: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    next_followup_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: When they last declined, booked or were closed or paused. Calls that the owner had
    #: planned before that are cancelled.
    halted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Never reset: the limit per lead is for good (finding 17).
    auto_recalls_total: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    __table_args__ = (
        UniqueConstraint("workspace_id", "contact_id", "is_demo", name="uq_lead_contact"),
        CheckConstraint("score BETWEEN 0 AND 100", name="ck_lead_score"),
        Index("ix_leads_contact", "contact_id"),
        Index("ix_leads_board", "workspace_id", "stage", "score"),
        Index("ix_leads_created", "workspace_id", "created_at"),
        Index("ix_leads_recent", "workspace_id", "last_interaction_at"),
        Index(
            "ix_leads_followup_due", "next_followup_at",
            postgresql_where=text("followup_state = 'active' AND next_followup_at IS NOT NULL"),
        ),
    )


class LeadScoreHistory(Base, WorkspaceMixin):
    """One row per scoring, so the owner can see why a score changed."""

    __tablename__ = "lead_score_history"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    lead_id: Mapped[str] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    #: The call that led to it, and the revision of its analysis. NULL: weights or
    #: a manual change did.
    call_id: Mapped[str | None] = mapped_column(String(36))
    analysis_rev: Mapped[int | None] = mapped_column(Integer)
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    previous_score: Mapped[int | None] = mapped_column(Integer)
    temperature: Mapped[str] = mapped_column(String(8), nullable=False)
    why: Mapped[str] = mapped_column(Text, nullable=False)
    next_action: Mapped[str | None] = mapped_column(Text)
    signals: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    #: Points per signal and the rules that overrode them.
    breakdown: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")

    __table_args__ = (
        # A repeated job finds its row. NULLs are distinct, so manual ones never clash.
        UniqueConstraint("lead_id", "call_id", "analysis_rev", name="uq_lead_score_call"),
        Index("ix_lead_scores_lead", "workspace_id", "lead_id", "id"),
    )


class FollowUpRun(Base, TimestampMixin, WorkspaceMixin):
    """A rule's decision about one step of one lead. Unique, so it is made once."""

    __tablename__ = "followup_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    lead_id: Mapped[str] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), nullable=False)
    #: ``hot_recall`` / ``warm_sequence`` / ``no_answer_retry``.
    rule: Mapped[str] = mapped_column(String(32), nullable=False)
    step: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), default=FollowUpStatus.SCHEDULED, server_default=FollowUpStatus.SCHEDULED.value
    )
    brief_id: Mapped[str | None] = mapped_column(
        ForeignKey("call_briefs.id", ondelete="SET NULL"), index=True
    )
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str | None] = mapped_column(String(255))

    __table_args__ = (
        UniqueConstraint("lead_id", "rule", "step", name="uq_followup_step"),
        Index("ix_followups_workspace_status", "workspace_id", "status"),
    )


class LeadPolicy(Base, TimestampMixin, WorkspaceMixin):
    """A workspace's own scoring weights and follow-up rules. No row: the defaults."""

    __tablename__ = "lead_policies"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    #: Serialised ``ScoringPolicy`` and ``FollowUpPolicy`` (``control_plane.leads.schemas``).
    scoring: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    followup: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")

    __table_args__ = (UniqueConstraint("workspace_id", name="uq_lead_policy_workspace"),)
