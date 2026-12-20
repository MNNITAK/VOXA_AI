"""CRM: contacts and the DIDs that route to agents."""

from __future__ import annotations

from datetime import datetime
from typing import Any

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
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from control_plane.db.models.base import Base, TimestampMixin, WorkspaceMixin, _now, _uuid
from core.config.enums import ContactStage, RoutingStrategy, UnknownCallerPolicy


# --------------------------------------------------------------------------- #
#  CRM
# --------------------------------------------------------------------------- #


class Contact(Base, TimestampMixin, WorkspaceMixin):
    """A person, identified by phone number.

    This is the CRM's subject and the thing :class:`CampaignContact` used to
    pretend to be. The distinction matters: a campaign row is one entry on one
    dial list, whereas a contact accumulates across every call, inbound or out,
    campaign or not. Identity is ``(workspace_id, phone_number)`` - the only
    key a phone system actually has at the moment a call arrives.
    """

    __tablename__ = "contacts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    #: E.164. Normalised on write so caller ID matches a stored contact.
    phone_number: Mapped[str] = mapped_column(String(32), nullable=False)

    name: Mapped[str | None] = mapped_column(String(160))
    email: Mapped[str | None] = mapped_column(String(255))
    company: Mapped[str | None] = mapped_column(String(160))
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)

    #: Values captured off calls, keyed by the agent's ``capture_fields``.
    #: Typed at write time against that schema rather than stored as whatever
    #: the model happened to emit.
    fields: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    stage: Mapped[str] = mapped_column(String(24), default=ContactStage.NEW)
    #: How we first met them: "inbound", "campaign:<id>", "import", "manual".
    source: Mapped[str] = mapped_column(String(64), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    #: Suppression list. Checked before any outbound dial. The same thing as the stage
    #: ``do_not_call``: change either with the two methods below.
    do_not_call: Mapped[bool] = mapped_column(Boolean, default=False)
    #: IANA zone of the person, for calling hours (§6.2 row 12).
    timezone: Mapped[str | None] = mapped_column(String(64))
    language: Mapped[str | None] = mapped_column(String(16))

    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_contacted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Set from the post-call follow-up. What the scheduler picks up.
    next_action_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_action: Mapped[str] = mapped_column(Text, default="")

    call_count: Mapped[int] = mapped_column(Integer, default=0)
    last_call_id: Mapped[str | None] = mapped_column(String(36))

    __table_args__ = (
        UniqueConstraint("workspace_id", "phone_number", name="uq_contact_identity"),
        Index("ix_contacts_stage", "workspace_id", "stage"),
        Index("ix_contacts_next_action", "next_action_at"),
        Index("ix_contacts_last_contacted", "workspace_id", "last_contacted_at"),
    )

    def set_do_not_call(self, blocked: bool) -> None:
        self.do_not_call = blocked
        if blocked:
            self.stage = ContactStage.DO_NOT_CALL
        elif self.stage == ContactStage.DO_NOT_CALL:
            self.stage = ContactStage.CONTACTED if self.call_count else ContactStage.NEW

    def move_to(self, stage: str) -> bool:
        """False: they are not to be called, and only :meth:`set_do_not_call` ends that."""
        if stage == ContactStage.DO_NOT_CALL:
            self.set_do_not_call(True)
        elif self.do_not_call:
            return False
        else:
            self.stage = stage
        return True


class PhoneNumber(Base, TimestampMixin, WorkspaceMixin):
    """A DID, and the agent that answers it.

    Inbound routing is a lookup on the dialled number, so this table is what
    makes an inbound call reach the right agent. Without it a SIP dispatch rule
    has nowhere to send the call.
    """

    __tablename__ = "phone_numbers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    #: E.164, globally unique - two workspaces cannot own the same DID.
    e164: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    label: Mapped[str] = mapped_column(String(120), default="")
    #: Which agent answers. Null means inbound calls to this number are
    #: rejected rather than answered by an arbitrary agent.
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id"))

    inbound_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    #: Used as caller ID for outbound calls from this workspace.
    outbound_caller_id: Mapped[bool] = mapped_column(Boolean, default=False)

    provider: Mapped[str] = mapped_column(String(64), default="")
    #: LiveKit inbound trunk this number arrives on.
    sip_trunk_id: Mapped[str | None] = mapped_column(String(64))
    monthly_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    # -- routing and registration (0007) -----------------------------------
    #: fixed_agent (workspace DID) or by_caller_id (the shared DID, §10).
    routing_strategy: Mapped[str] = mapped_column(
        String(24), default=RoutingStrategy.FIXED_AGENT, server_default=RoutingStrategy.FIXED_AGENT.value
    )
    unknown_caller_policy: Mapped[str] = mapped_column(
        String(16), default=UnknownCallerPolicy.REJECT, server_default=UnknownCallerPolicy.REJECT.value
    )
    fallback_agent_id: Mapped[str | None] = mapped_column(String(36))
    #: LiveKit outbound trunk for this DID; required for third-party outbound.
    outbound_trunk_id: Mapped[str | None] = mapped_column(String(64))
    #: Admin-recorded DLT/header registration (A3, finding 4).
    registered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    registration_ref: Mapped[str | None] = mapped_column(String(255))
    #: The platform's shared DID: only personal_self, verification and admin calls.
    is_shared: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    __table_args__ = (Index("ix_numbers_workspace_active", "workspace_id", "is_active"),)
