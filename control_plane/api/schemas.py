"""Request and response models for the REST API.

Agent configuration is *not* redefined here - the endpoints take and return
:class:`core.config.schemas.AgentConfig` directly, so the dashboard form, the
database row and the engine all validate against one definition.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from control_plane.briefs.why import Why
from core.config.enums import ContactStage, RoutingStrategy, UnknownCallerPolicy
from core.config.schemas import AgentConfig, ProviderChain


class AgentCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    config: AgentConfig
    #: False: saved, but taking no calls until it is switched on.
    is_active: bool = True
    #: Any string of the client's. The same one again answers with the agent it made.
    request_key: str | None = Field(default=None, min_length=8, max_length=100)


class AgentUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    config: AgentConfig | None = None
    is_active: bool | None = None


class AgentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    description: str
    config: dict[str, Any]
    is_active: bool
    version: int
    created_at: datetime
    updated_at: datetime
    #: False when some modality has no configured credential at all, so the
    #: agent would connect a call and then sit in silence.
    ready: bool = True
    missing_credentials: dict[str, list[str]] = Field(default_factory=dict)
    #: For admins: the agent works, but something it relies on has no backup.
    #: ``{code, provider, language}``; the dashboard has the words.
    warnings: list[dict[str, str]] = Field(default_factory=list)


class CredentialIn(BaseModel):
    provider: str = Field(min_length=1, max_length=64)
    #: Write-only. Never returned by any endpoint.
    secret: str = Field(min_length=1)
    label: str = ""
    settings: dict[str, Any] = Field(default_factory=dict)


class CredentialOptionsIn(BaseModel):
    settings: dict[str, Any]


class CredentialOut(BaseModel):
    provider: str
    name: str
    modalities: list[str]
    configured: bool
    hint: str | None = None
    label: str | None = None
    verified: bool | None = None
    verified_at: str | None = None
    error: str | None = None
    env_fallback_keys: list[str] = Field(default_factory=list)
    docs_url: str = ""
    #: Options this provider needs with its key, and their values. Never secret.
    option_names: list[str] = Field(default_factory=list)
    settings: dict[str, Any] = Field(default_factory=dict)


class PhoneNumberIn(BaseModel):
    e164: str = Field(min_length=4, max_length=32)
    label: str = ""
    #: Which agent answers. Null means inbound calls are rejected.
    agent_id: str | None = None
    inbound_enabled: bool = True
    outbound_caller_id: bool = False
    provider: str = ""
    sip_trunk_id: str | None = None
    monthly_cost_usd: float = 0.0


class AdminPhoneNumberIn(PhoneNumberIn):
    #: The workspace that gets the number. Defaults to the admin's own.
    workspace_id: str | None = None


class PhoneNumberUpdate(BaseModel):
    label: str | None = None
    agent_id: str | None = None
    inbound_enabled: bool | None = None
    outbound_caller_id: bool | None = None
    is_active: bool | None = None


class PhoneNumberOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    e164: str
    label: str
    agent_id: str | None
    inbound_enabled: bool
    outbound_caller_id: bool
    provider: str
    sip_trunk_id: str | None
    monthly_cost_usd: float
    is_active: bool
    #: ``fixed_agent``: ``agent_id`` answers. ``by_caller_id``: the shared number, where a
    #: user reaches their own assistant after their PIN. Set by an admin.
    routing_strategy: RoutingStrategy
    #: Who answers people we do not know, with ``by_caller_id``.
    unknown_caller_policy: UnknownCallerPolicy
    created_at: datetime


class AdminPhoneNumberOut(PhoneNumberOut):
    workspace_id: str
    is_shared: bool
    outbound_trunk_id: str | None
    registered_at: datetime | None
    registration_ref: str | None


class AdminPhoneNumberUpdate(BaseModel):
    """What lets a workspace call other people from its number (§6.2, check 5)."""

    model_config = ConfigDict(extra="forbid")

    #: LiveKit outbound trunk that presents this number. Empty: none.
    outbound_trunk_id: str | None = Field(default=None, max_length=64)
    #: True once the number is registered with the operator (DLT/header); false takes it back.
    registered: bool | None = None
    registration_ref: str | None = Field(default=None, max_length=255)
    #: ``by_caller_id`` makes it the shared number: it then only calls users
    #: themselves, and no longer third parties.
    routing_strategy: RoutingStrategy | None = None
    unknown_caller_policy: UnknownCallerPolicy | None = None


class InboundResolveRequest(BaseModel):
    """Sent by the worker the moment an inbound call lands."""

    #: The number the caller dialled - what we route on.
    dialled: str
    #: Caller ID. Frequently absent or malformed, so never required.
    caller: str | None = None
    room_name: str
    sip_call_id: str | None = None


class ContactOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    phone_number: str
    name: str | None
    email: str | None
    company: str | None
    tags: list[str]
    fields: dict[str, Any]
    stage: str
    source: str
    notes: str
    do_not_call: bool
    first_seen_at: datetime
    last_contacted_at: datetime | None
    next_action_at: datetime | None
    next_action: str
    call_count: int
    last_call_id: str | None


class ContactUpdate(BaseModel):
    name: str | None = None
    email: str | None = None
    company: str | None = None
    tags: list[str] | None = None
    #: ``do_not_call`` is the same as the flag below.
    stage: ContactStage | None = None
    notes: str | None = None
    do_not_call: bool | None = None
    next_action: str | None = None
    next_action_at: datetime | None = None
    #: Merged into the contact's captured fields rather than replacing them.
    fields: dict[str, Any] | None = None


class ContactDetail(ContactOut):
    """A contact plus its call history - the CRM timeline."""

    calls: list[dict[str, Any]] = Field(default_factory=list)
    #: The capture schema of the agents that have called them, so the UI can
    #: label and order fields instead of dumping raw JSON keys.
    field_schema: list[dict[str, Any]] = Field(default_factory=list)


class CallCreate(BaseModel):
    agent_id: str
    phone_number: str
    variables: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    #: Per-call overrides layered on the stored agent config.
    overrides: dict[str, Any] = Field(default_factory=dict)
    #: With its UTC offset. The call is ``scheduled`` until then.
    scheduled_at: AwareDatetime | None = None


class WebCallCreate(BaseModel):
    """A browser test call. No phone number - the caller is already on WebRTC."""

    agent_id: str
    variables: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


class BatchCallCreate(BaseModel):
    agent_id: str
    contacts: list[dict[str, Any]] = Field(min_length=1, max_length=5_000)
    concurrency: int = Field(default=3, ge=1, le=50)
    metadata: dict[str, Any] = Field(default_factory=dict)
    overrides: dict[str, Any] = Field(default_factory=dict)


class CallOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    agent_id: str | None
    campaign_id: str | None
    direction: str
    status: str
    phone_number: str | None
    room_name: str | None
    scheduled_at: datetime | None
    started_at: datetime | None
    ended_at: datetime | None
    duration_s: float
    summary: str | None
    outcome: str
    sentiment: str
    cost_total: float
    avg_latency_ms: float
    turns: int
    interruptions: int
    language: str | None
    attempt: int
    error: str | None
    created_at: datetime


class CallLaunched(CallOut):
    #: Why it will be refused or put off, as things are. Null: nothing stands in its way.
    why: Why | None = None


class CallDetail(CallOut):
    transcript: list[dict[str, Any]]
    events: list[dict[str, Any]]
    metrics: dict[str, Any]
    cost_breakdown: dict[str, Any]
    providers_used: dict[str, Any]
    extracted: dict[str, Any]
    variables: dict[str, Any]
    recording_path: str | None
    #: Why it was not dialled, or will not be.
    why: Why | None = None


class CampaignCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    agent_id: str
    contacts: list[dict[str, Any]] = Field(default_factory=list)
    concurrency: int = Field(default=3, ge=1, le=50)
    max_attempts: int = Field(default=2, ge=1, le=10)
    retry_delay_minutes: int = Field(default=30, ge=1, le=1_440)
    calling_window: str | None = None
    scheduled_at: datetime | None = None
    overrides: dict[str, Any] = Field(default_factory=dict)


class CampaignOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    agent_id: str
    status: str
    concurrency: int
    max_attempts: int
    retry_delay_minutes: int
    calling_window: str | None
    scheduled_at: datetime | None
    total_contacts: int
    completed_contacts: int
    created_at: datetime


class ProviderProfileIn(BaseModel):
    name: str
    modality: str
    chain: ProviderChain
    description: str = ""
    is_default: bool = False


class ChainTestRequest(BaseModel):
    """Ad-hoc failover-chain test from the Providers page."""

    modality: str
    chain: ProviderChain
    #: Text to synthesise / prompt to send. Ignored for STT.
    sample: str = "This is a test of the voice platform."
    language: str = "en-US"


class Paginated(BaseModel):
    items: list[Any]
    total: int
    limit: int
    offset: int
