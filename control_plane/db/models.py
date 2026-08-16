"""Database schema.

SQLite by default so the platform runs with zero setup, but every column type
here is Postgres-compatible - moving to Postgres is a ``DATABASE_URL`` change.
Agent configuration is stored as JSON rather than exploded into columns: the
config contract lives in :mod:`core.config.schemas`, and duplicating it in DDL
would guarantee the two drift apart.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from core.config.enums import (
    CallDirection,
    CallOutcome,
    CallStatus,
    CampaignStatus,
    ContactStage,
    Sentiment,
)

#: Every customer shares one deployment, so every tenant-owned row carries a
#: workspace. Rows that predate workspaces - and rows created by scripts that
#: do not care - land here, which keeps existing installs working unchanged.
DEFAULT_WORKSPACE_ID = "default"


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class WorkspaceMixin:
    """Tenant key.

    Not a ForeignKey: the column is added to tables that already hold rows, and
    SQLite cannot add a constrained column via ALTER. The scoping guarantee is
    enforced in the query layer (:mod:`control_plane.api.deps`), which is where
    it has to live anyway - a database constraint cannot stop a handler that
    simply forgets to filter.
    """

    workspace_id: Mapped[str] = mapped_column(
        String(36), default=DEFAULT_WORKSPACE_ID, nullable=False, index=True
    )


# --------------------------------------------------------------------------- #
#  Workspaces
# --------------------------------------------------------------------------- #


class Workspace(Base, TimestampMixin):
    """One customer.

    Created by hand during onboarding - there is deliberately no signup flow.
    The API key on the workspace is what scopes every request to it.
    """

    __tablename__ = "workspaces"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    #: Business type, e.g. "dental". Drives which template the wizard offers.
    industry: Mapped[str] = mapped_column(String(64), default="")
    #: Hashed, never stored in plaintext. Compared with secrets.compare_digest.
    api_key_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    #: Last 4 characters, so an operator can identify a key without seeing it.
    api_key_hint: Mapped[str] = mapped_column(String(16), default="")

    #: Links this workspace to an organisation in the external identity provider.
    #: Nullable because hand-created workspaces predate it and self-hosted
    #: installs never set it - those authenticate with the workspace API key
    #: instead. The workspace id stays the tenant key either way, so adopting a
    #: provider never re-keys the ``workspace_id`` already on every tenant row.
    #: Unique: two workspaces claiming one organisation is not a preference but
    #: a corruption - ``workspace_for_org`` reads it with ``scalar_one_or_none``
    #: and would raise on the second row, turning every sign-in for that tenant
    #: into a 500. The index is what makes concurrent first-time sign-ins safe.
    #: Nullable, and both SQLite and Postgres permit repeated NULLs, so
    #: hand-created and self-hosted workspaces are unaffected.
    clerk_org_id: Mapped[str | None] = mapped_column(String(64), index=True, unique=True)

    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    #: What the customer is billed per minute. Recorded per workspace so a
    #: price change never silently re-rates an existing agreement.
    rate_per_minute_usd: Mapped[float] = mapped_column(Float, default=0.045)
    #: Hard ceilings. A workspace past its cap cannot start new calls.
    monthly_minute_cap: Mapped[int | None] = mapped_column(Integer)
    max_concurrent_calls: Mapped[int] = mapped_column(Integer, default=5)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    notes: Mapped[str] = mapped_column(Text, default="")


# --------------------------------------------------------------------------- #
#  Users
# --------------------------------------------------------------------------- #


class User(Base, TimestampMixin):
    """A person who signs in to the dashboard.

    Deliberately thin. Identity - password handling, OAuth, verification,
    sessions, and which organisations a person belongs to - lives with the
    external provider; duplicating any of it here would create two sources of
    truth for who someone is.

    This table exists so application rows can reference an author (who created
    this agent, who applied that credit) with a foreign key that survives the
    provider being swapped, and so the admin panel can list customers without a
    network call.

    Membership is *not* stored here: it arrives in the request token, which is
    the only version that cannot go stale. A cached copy could disagree with the
    provider, and a stale membership row is an access-control bug.
    """

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    #: Subject id from the identity provider. Unique, and the join key when a
    #: request arrives carrying a verified token.
    external_id: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    email: Mapped[str] = mapped_column(String(320), default="", index=True)
    name: Mapped[str] = mapped_column(String(160), default="")
    #: Platform staff, not a customer. This is what separates the admin panel
    #: from the customer panel, and it is deliberately a column rather than a
    #: token claim so revoking it takes effect immediately.
    is_platform_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# --------------------------------------------------------------------------- #
#  Agents
# --------------------------------------------------------------------------- #


class Agent(Base, TimestampMixin, WorkspaceMixin):
    __tablename__ = "agents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    #: Serialised :class:`core.config.schemas.AgentConfig`.
    config: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    #: Bumped on every save so a running call can detect a config change.
    version: Mapped[int] = mapped_column(Integer, default=1)

    calls: Mapped[list["Call"]] = relationship(back_populates="agent")

    __table_args__ = (Index("ix_agents_active", "is_active"),)


# --------------------------------------------------------------------------- #
#  Credentials
# --------------------------------------------------------------------------- #


class Credential(Base, TimestampMixin):
    """An encrypted provider API key.

    The plaintext secret is never stored or returned by the API - only
    ``ciphertext`` (Fernet) and a masked hint for the dashboard to display.
    """

    __tablename__ = "credentials"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    provider: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    label: Mapped[str] = mapped_column(String(120), default="")
    ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    #: e.g. ``sk-…4f2a`` - enough to identify the key without exposing it.
    hint: Mapped[str] = mapped_column(String(32), default="")
    #: Non-secret provider options (Azure region, custom base URL, …).
    settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_verify_ok: Mapped[bool | None] = mapped_column(Boolean)
    last_verify_error: Mapped[str | None] = mapped_column(Text)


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

    agent: Mapped["Agent | None"] = relationship(back_populates="calls")
    campaign: Mapped["Campaign | None"] = relationship(back_populates="calls")

    __table_args__ = (
        Index("ix_calls_status", "status"),
        Index("ix_calls_started", "started_at"),
        Index("ix_calls_agent", "agent_id"),
        Index("ix_calls_campaign", "campaign_id"),
    )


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
    #: Suppression list. Checked before any outbound dial.
    do_not_call: Mapped[bool] = mapped_column(Boolean, default=False)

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

    __table_args__ = (Index("ix_numbers_workspace_active", "workspace_id", "is_active"),)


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

    total_contacts: Mapped[int] = mapped_column(Integer, default=0)
    completed_contacts: Mapped[int] = mapped_column(Integer, default=0)

    calls: Mapped[list["Call"]] = relationship(back_populates="campaign")
    contacts: Mapped[list["CampaignContact"]] = relationship(
        back_populates="campaign", cascade="all, delete-orphan"
    )


class CampaignContact(Base, TimestampMixin):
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


# --------------------------------------------------------------------------- #
#  Provider routing
# --------------------------------------------------------------------------- #


class ProviderProfile(Base, TimestampMixin):
    """A named, reusable failover ladder.

    Lets an operator define "Mandarin stack" once and attach it to many agents,
    instead of re-picking providers per agent.
    """

    __tablename__ = "provider_profiles"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    modality: Mapped[str] = mapped_column(String(16), nullable=False)
    #: Serialised :class:`core.config.schemas.ProviderChain`.
    chain: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    description: Mapped[str] = mapped_column(Text, default="")

    __table_args__ = (Index("ix_profiles_modality", "modality"),)


# --------------------------------------------------------------------------- #
#  VAD telemetry
# --------------------------------------------------------------------------- #


class VadSession(Base, TimestampMixin, WorkspaceMixin):
    """One row per call: how the detector was configured, and what it did.

    Split from the chunks deliberately. Rendering the header of the VAD
    debugger - configuration, counts, the issue list - must not require
    inflating every chunk of a twenty-minute call, so the rollup is computed
    once at ingest and read back as a single row.

    ``config`` is the load-bearing column. A threshold comparison read six
    months from now is meaningless without the thresholds that were in force,
    and those change: this records what actually ran, straight off the live
    detector, not what today's sensitivity mapping would produce.
    """

    __tablename__ = "vad_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    call_id: Mapped[str] = mapped_column(
        ForeignKey("calls.id", ondelete="CASCADE"), nullable=False, unique=True, index=True
    )
    agent_id: Mapped[str | None] = mapped_column(String(36), index=True)

    #: Wire format of the chunks, so an old trace stays readable after a codec
    #: change rather than decoding to nonsense.
    format_version: Mapped[int] = mapped_column(Integer, default=1)
    algorithm: Mapped[str] = mapped_column(String(64), default="")
    config_version: Mapped[int] = mapped_column(Integer, default=0)
    #: Full :meth:`EnergyVAD.config_snapshot` output.
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    frame_ms: Mapped[float] = mapped_column(Float, default=20.0)
    frame_count: Mapped[int] = mapped_column(Integer, default=0)
    #: Epoch seconds of frame 0, so transcript and engine events - which carry
    #: epoch timestamps - can be placed on the trace's millisecond axis exactly
    #: rather than approximately.
    started_epoch: Mapped[float] = mapped_column(Float, default=0.0)
    #: Chunks the worker had to discard under back-pressure. Non-zero means the
    #: timeline has a hole, and the UI must say so rather than draw a
    #: continuous line through missing data.
    dropped_chunks: Mapped[int] = mapped_column(Integer, default=0)

    #: Rollup metrics, computed at ingest. See services.vad.summarise.
    summary: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    #: Investigation candidates, computed at ingest. Never called bugs.
    issues: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)

    __table_args__ = (Index("ix_vad_sessions_agent", "agent_id"),)


class VadChunk(Base):
    """A compressed run of frames.

    One row per few seconds of audio rather than one per 20 ms frame: at 50
    frames a second, a row per frame would be 9,000 inserts for a three-minute
    call and would make the table the largest in the database by two orders of
    magnitude. Columnar-plus-zlib measures ~12x smaller than the equivalent
    JSON while staying byte-exact on decode.

    No TimestampMixin: these are immutable, they are written once in bulk, and
    two extra datetimes per row is real overhead at this row count. The parent
    :class:`VadSession` carries the timestamps.
    """

    __tablename__ = "vad_chunks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    call_id: Mapped[str] = mapped_column(
        ForeignKey("calls.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: Ordering key within the call. Unique with call_id so a retried upload
    #: cannot duplicate a chunk - the worker may resend after a failure.
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    frame_count: Mapped[int] = mapped_column(Integer, nullable=False)
    start_ms: Mapped[float] = mapped_column(Float, nullable=False)
    frame_ms: Mapped[float] = mapped_column(Float, default=20.0)
    codec: Mapped[str] = mapped_column(String(32), default="zlib-columnar-v1")
    payload: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)

    __table_args__ = (
        UniqueConstraint("call_id", "seq", name="uq_vad_chunk_call_seq"),
        Index("ix_vad_chunks_call_start", "call_id", "start_ms"),
    )
