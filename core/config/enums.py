"""Canonical enumerations shared by the engine, control plane and dashboard.

These are the single source of truth. The dashboard fetches them from
``GET /api/v1/meta/enums`` rather than hardcoding option lists, so adding a
provider or language here makes it appear in the UI with no frontend change.
"""

from __future__ import annotations

from enum import Enum


class StrEnum(str, Enum):
    """``str``-backed enum that serialises to its value."""

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.value


# --------------------------------------------------------------------------- #
#  Modalities & providers
# --------------------------------------------------------------------------- #


class Modality(StrEnum):
    STT = "stt"
    TTS = "tts"
    LLM = "llm"
    TELEPHONY = "telephony"


class STTProviderId(StrEnum):
    DEEPGRAM = "deepgram"
    OPENAI = "openai"
    ASSEMBLYAI = "assemblyai"
    GOOGLE = "google"
    AZURE = "azure"
    SARVAM = "sarvam"


class TTSProviderId(StrEnum):
    ELEVENLABS = "elevenlabs"
    CARTESIA = "cartesia"
    OPENAI = "openai"
    DEEPGRAM = "deepgram"
    RUMIK = "rumik"
    AZURE = "azure"
    SARVAM = "sarvam"


class LLMProviderId(StrEnum):
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GEMINI = "gemini"
    GROQ = "groq"
    OPENROUTER = "openrouter"
    #: The model is the name of a deployment.
    AZURE = "azure"


class TelephonyProviderId(StrEnum):
    LIVEKIT_SIP = "livekit_sip"
    TWILIO = "twilio"
    EXOTEL = "exotel"
    TELNYX = "telnyx"
    PLIVO = "plivo"


# --------------------------------------------------------------------------- #
#  Agent behaviour
# --------------------------------------------------------------------------- #


class AgentRole(StrEnum):
    SALES = "sales"
    SUPPORT = "support"
    RECEPTIONIST = "receptionist"
    APPOINTMENT_SETTER = "appointment_setter"
    SURVEY = "survey"
    COLLECTIONS = "collections"
    LEAD_QUALIFICATION = "lead_qualification"
    CUSTOM = "custom"


class Personality(StrEnum):
    PROFESSIONAL = "professional"
    FRIENDLY = "friendly"
    EMPATHETIC = "empathetic"
    CONCISE = "concise"
    ENTHUSIASTIC = "enthusiastic"
    FORMAL = "formal"
    CASUAL = "casual"


class SpeakingStyle(StrEnum):
    NATURAL = "natural"
    CRISP = "crisp"
    WARM = "warm"
    AUTHORITATIVE = "authoritative"
    CONVERSATIONAL = "conversational"


class ResponseLength(StrEnum):
    """Maps to a token ceiling and a prompt directive - see ``prompt.py``."""

    TERSE = "terse"
    SHORT = "short"
    MEDIUM = "medium"
    DETAILED = "detailed"


class TranslationMode(StrEnum):
    NONE = "none"
    #: Understand any input language, always reply in ``output_language``.
    RESPOND_IN_OUTPUT_LANGUAGE = "respond_in_output_language"
    #: Detect the caller's language and mirror it back.
    MIRROR_CALLER = "mirror_caller"


# --------------------------------------------------------------------------- #
#  Call lifecycle
# --------------------------------------------------------------------------- #


class CallDirection(StrEnum):
    OUTBOUND = "outbound"
    INBOUND = "inbound"
    WEB = "web"


class CallStatus(StrEnum):
    QUEUED = "queued"
    SCHEDULED = "scheduled"
    DIALING = "dialing"
    RINGING = "ringing"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    NO_ANSWER = "no_answer"
    BUSY = "busy"
    #: The callee pressed decline. Kept apart from ``failed`` so that nothing
    #: redials somebody who said no.
    DECLINED = "declined"
    CANCELED = "canceled"
    TRANSFERRED = "transferred"

    @property
    def is_terminal(self) -> bool:
        return self in _TERMINAL_STATUSES


_TERMINAL_STATUSES = frozenset(
    {
        CallStatus.COMPLETED,
        CallStatus.FAILED,
        CallStatus.NO_ANSWER,
        CallStatus.DECLINED,
        CallStatus.BUSY,
        CallStatus.CANCELED,
        CallStatus.TRANSFERRED,
    }
)


class CallOutcome(StrEnum):
    GOAL_ACHIEVED = "goal_achieved"
    PARTIAL = "partial"
    NOT_INTERESTED = "not_interested"
    CALLBACK_REQUESTED = "callback_requested"
    TRANSFERRED_TO_HUMAN = "transferred_to_human"
    VOICEMAIL = "voicemail"
    UNREACHABLE = "unreachable"
    UNKNOWN = "unknown"


class Sentiment(StrEnum):
    POSITIVE = "positive"
    NEUTRAL = "neutral"
    NEGATIVE = "negative"
    MIXED = "mixed"


class Speaker(StrEnum):
    AGENT = "agent"
    USER = "user"
    SYSTEM = "system"
    TOOL = "tool"


class CampaignStatus(StrEnum):
    DRAFT = "draft"
    #: Queued for a future start time. Referenced by the campaigns API when
    #: ``scheduled_at`` is supplied; its absence used to raise AttributeError.
    SCHEDULED = "scheduled"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELED = "canceled"


class ContactStage(StrEnum):
    """Where a person sits in the pipeline.

    Deliberately generic: a clinic thinks in "booked", a broker in "qualified".
    The label is renamed per workspace in the UI; the underlying stage is fixed
    so reporting stays comparable across businesses.
    """

    NEW = "new"
    CONTACTED = "contacted"
    QUALIFIED = "qualified"
    BOOKED = "booked"
    WON = "won"
    LOST = "lost"
    DO_NOT_CALL = "do_not_call"


class CaptureType(StrEnum):
    """Types an agent can capture off a call into the CRM."""

    STRING = "string"
    NUMBER = "number"
    BOOLEAN = "boolean"
    DATE = "date"
    TIME = "time"
    DATETIME = "datetime"
    EMAIL = "email"
    PHONE = "phone"
    ENUM = "enum"


class ProviderHealth(StrEnum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"
    UNCONFIGURED = "unconfigured"


# --------------------------------------------------------------------------- #
#  Tenancy, trust and the call lifecycle (ARCHITECTURE §3, frozen in W0-1)
# --------------------------------------------------------------------------- #


class TrustLevel(StrEnum):
    """Workspace trust (A3). Third-party dialing needs ``approved`` + a registered DID."""

    SANDBOX = "sandbox"
    APPROVED = "approved"
    SUSPENDED = "suspended"


class Principal(StrEnum):
    """Who is on the other end of a call, for tool authorisation (§7.3)."""

    USER = "user"
    THIRD_PARTY = "third_party"
    UNKNOWN = "unknown"


class FinalSource(StrEnum):
    """Which path finalised a call record. Upgrades one way only (§5.7)."""

    NONE = "none"
    RECONCILED = "reconciled"
    REPORTED = "reported"


class AnalysisStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class RoutingStrategy(StrEnum):
    """How an inbound call to a DID picks its agent (§10)."""

    FIXED_AGENT = "fixed_agent"
    BY_CALLER_ID = "by_caller_id"


class UnknownCallerPolicy(StrEnum):
    REJECT = "reject"
    INFO_AGENT = "info_agent"


class LeadStage(StrEnum):
    """Where a lead is in the pipeline. The owner's to change; calls only move it forward."""

    NEW = "new"
    CONTACTED = "contacted"
    QUALIFIED = "qualified"
    BOOKED = "booked"
    WON = "won"
    LOST = "lost"


class LeadTemperature(StrEnum):
    HOT = "hot"
    WARM = "warm"
    COLD = "cold"


class FollowUpState(StrEnum):
    """Whether a lead is called again without being asked."""

    ACTIVE = "active"
    #: By the owner, who can resume it.
    PAUSED = "paused"
    #: Nothing more to try, or cold.
    PARKED = "parked"
    #: Booked, declined, opted out or closed.
    STOPPED = "stopped"


class FollowUpStatus(StrEnum):
    SCHEDULED = "scheduled"
    DONE = "done"
    SKIPPED = "skipped"
    #: Something the owner did replaced it.
    SUPERSEDED = "superseded"


class KnowledgeStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"


class FactSheetStatus(StrEnum):
    #: There is a draft the owner has not approved.
    DRAFT = "draft"
    APPROVED = "approved"


class SimRunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class CampaignKind(StrEnum):
    CAMPAIGN = "campaign"
    INTENT_BATCH = "intent_batch"


class UsagePool(StrEnum):
    """Global daily budget pools (§6.7)."""

    SELF = "self"
    SANDBOX = "sandbox"
    APPROVED = "approved"
    PLATFORM = "platform"


class UsageSourceKind(StrEnum):
    CALL = "call"
    LLM = "llm"
    SIM = "sim"
    WEB_CALL = "web_call"
    VERIFICATION = "verification"
    #: A provider request an admin made to see whether it works.
    PROBE = "probe"


class UsageCategory(StrEnum):
    CALLS = "calls"
    SECONDS = "seconds"
    USD = "usd"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    DEAD = "dead"
