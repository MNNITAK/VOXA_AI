"""Call Brief contract (ARCHITECTURE §4). Frozen in W0-1.

A Call Brief is the durable description of one outbound call intent: who to
call, why, within what limits, when, and what to do with the result. Every
PSTN dial is an attempt of a brief (A6), so this module is the shared language
of the briefs API (F5), the dialer (F2), the gate (F3), plan compilation and
post-call evaluation.

Rules the schema alone cannot express (enforced by the service layer):

* The workspace always comes from ``Scope``; it is never a field here.
* References (agent, contact, campaign, parent, escalation phone) are validated
  with ``get_scoped`` - another workspace's id is a 404, not a link.
* ``purpose`` is never accepted from clients. The gate derives it, and
  re-derives it on every attempt (§4.2): see :func:`derive_purpose`.
* Verification calls are not briefs (§11.1 P1).

The status machine (§4.1) is :data:`BRIEF_TRANSITIONS`; the dial journal's
attempt states (§5.2) are :data:`ATTEMPT_TRANSITIONS`. Both are data, so the
dialer, reconciler and tests share one definition.
"""

from __future__ import annotations

from datetime import time
from decimal import Decimal
from typing import Annotated, Any, Literal, Union

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from core.config.enums import CallOutcome, StrEnum

# --------------------------------------------------------------------------- #
#  Vocabulary
# --------------------------------------------------------------------------- #

Purpose = Literal["personal_self", "verification", "service", "promotional"]
BriefKind = Literal["reminder", "wakeup", "followup", "scheduled_intent", "recall", "campaign"]
RetryOn = Literal["no_answer", "busy", "failed", "voicemail", "no_response", "unknown"]
StopCondition = Literal["answered", "goal_achieved", "opted_out", "declined"]
#: ``system:migration`` marks drafts created by the 0009 backfill.
#: ``api:launch`` marks the brief behind one ``POST /calls`` call (:data:`LAUNCHED`).
CreatedBy = Literal[
    "user", "api", "api:launch", "system:lead_engine", "tool:personal", "admin", "system:migration"
]
#: Such a brief is one attempt at one call that exists already. It is never
#: retried: its campaign, or the operator, launches another.
LAUNCHED = "api:launch"

#: Kinds whose effective purpose is ``personal_self`` when aimed at the user's
#: own verified phone, and which fail-and-notify instead of deferring (§6.7).
PERSONAL_KINDS: frozenset[str] = frozenset({"reminder", "wakeup"})

#: E.164 with a leading ``+``. The ``+91``-only rule is a gate check
#: (``COUNTRY_NOT_ALLOWED``), not a schema rule, so the error is explicit.
E164 = Annotated[str, Field(pattern=r"^\+[1-9]\d{6,14}$")]


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=False)


# --------------------------------------------------------------------------- #
#  Spec
# --------------------------------------------------------------------------- #


class BriefTarget(_Base):
    phone: E164
    contact_id: str | None = None
    name: str | None = None
    language: str | None = None
    timezone: str | None = None


class PriceLimits(_Base):
    """The hard price line for bargaining presets (§11.2 B6, ``PriceGuard``)."""

    currency: Literal["INR"] = "INR"
    side: Literal["buyer", "seller"]
    target: Decimal
    walk_away: Decimal

    @model_validator(mode="after")
    def _walk_away_is_beyond_target(self) -> PriceLimits:
        # A buyer walks away *above* target; a seller *below* it.
        if self.side == "buyer" and self.walk_away < self.target:
            raise ValueError("buyer walk_away must be >= target")
        if self.side == "seller" and self.walk_away > self.target:
            raise ValueError("seller walk_away must be <= target")
        return self


class BriefConstraints(_Base):
    max_duration_s: int = Field(300, ge=30, le=900)
    must_not_say: list[str] = []
    escalate_when: list[str] = []
    #: What the agent may commit to on the owner's behalf; anything else is
    #: "I will confirm and call back".
    authority: list[str] = []
    price: PriceLimits | None = None
    tone: str | None = None
    #: Honoured as False only while the effective purpose is personal_self (§4.2).
    disclose_ai: bool = True
    recording_notice: bool = True
    #: Must reference a verified ``user_phones`` row of the same user (validated
    #: in the service layer, §6.6).
    escalation_phone_id: str | None = None


class CaptureField(_Base):
    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    type: Literal["string", "number", "integer", "boolean", "date", "datetime", "phone", "email"] = (
        "string"
    )
    description: str = ""
    required: bool = False


class CaptureSpec(_Base):
    """Structured values the call must extract; checked deterministically (§4.5)."""

    fields: list[CaptureField] = []


class SuccessCriteria(_Base):
    description: str
    #: Capture fields that must be present and well-typed for success.
    required_fields: list[str] = []


class RetryPolicy(_Base):
    max: int = Field(2, ge=0, le=10)
    backoff_s: list[int] = [900, 3600]
    only_if: list[RetryOn] = ["no_answer", "busy"]


class TimeWindow(_Base):
    """Local-time window in the brief's timezone; ``end < start`` wraps midnight."""

    start: time
    end: time


class BriefSchedule(_Base):
    run_at: AwareDatetime | None = None
    timezone: str
    window: TimeWindow | None = None
    #: RRULE (RFC 5545) evaluated in ``timezone``; makes the brief a series.
    recurrence: str | None = None
    retries: RetryPolicy = RetryPolicy()
    expires_at: AwareDatetime | None = None
    stop_conditions: list[StopCondition] = ["goal_achieved", "opted_out"]


class BriefContext(_Base):
    """Known facts. The agent may state only these; it never invents (§4.4)."""

    facts: dict[str, str] = {}
    text: str | None = Field(None, max_length=4000)


class PersonaOverride(_Base):
    name: str | None = None
    voice_id: str | None = None
    language: str | None = None
    speaking_style: str | None = None


# -- on_complete actions (discriminated on ``type``) ---------------------------


class UpdateCrm(_Base):
    type: Literal["update_crm"] = "update_crm"
    stage: str | None = None
    tags: list[str] = []
    copy_captured: bool = True


class CreateTask(_Base):
    type: Literal["create_task"] = "create_task"
    title: str
    due_in_s: int | None = None


class SendWebhook(_Base):
    type: Literal["send_webhook"] = "send_webhook"
    subscription_id: str


class NotifyOwner(_Base):
    type: Literal["notify_owner"] = "notify_owner"
    channels: list[Literal["telegram", "email", "dashboard"]] = ["dashboard"]
    only_if: Literal["always", "success", "failure"] = "always"


class ScheduleBrief(_Base):
    type: Literal["schedule_brief"] = "schedule_brief"
    #: Partial BriefCreate, merged over the parent's spec.
    template: dict[str, Any]
    delay_s: int = Field(86400, ge=60)


OnComplete = Annotated[
    Union[UpdateCrm, CreateTask, SendWebhook, NotifyOwner, ScheduleBrief],
    Field(discriminator="type"),
]


class BriefCreate(_Base):
    """``POST /briefs`` body and the stored ``call_briefs.spec``."""

    kind: BriefKind
    preset: str | None = None
    target: BriefTarget
    agent_id: str | None = None
    persona_override: PersonaOverride | None = None
    objective: str = Field(min_length=1, max_length=2000)
    context: BriefContext = BriefContext()
    constraints: BriefConstraints = BriefConstraints()
    capture: CaptureSpec = CaptureSpec()
    success_criteria: SuccessCriteria | None = None
    schedule: BriefSchedule
    on_complete: list[OnComplete] = []
    idempotency_key: str | None = Field(None, max_length=255)
    parent_brief_id: str | None = None
    campaign_id: str | None = None
    #: Business preset aimed at the user's own verified phone (§9.3).
    self_demo: bool = False


class BriefResult(_Base):
    """Written by the ``call.analyze`` job (§4.5)."""

    success: bool | None
    outcome: CallOutcome
    summary: str
    captured: dict[str, Any] = {}
    final_values: dict[str, Any] = {}
    reason: str = ""
    violations: list[str] = []
    next_action: str | None = None
    call_id: str
    evaluated_at: AwareDatetime


# --------------------------------------------------------------------------- #
#  Effective purpose (§4.2)
# --------------------------------------------------------------------------- #


def derive_purpose(
    kind: BriefKind, *, preset: str | None, target_is_own_verified_phone: bool
) -> Purpose:
    """The purpose the gate assigns to one attempt.

    ``target_is_own_verified_phone`` means: a currently verified ``user_phones``
    row of the brief's user, not in cooling-off. Re-evaluated every attempt, so
    revoking verification re-classifies the next attempt (finding 14).
    ``verification`` is never derived here; only the OTP path produces it.
    """
    if target_is_own_verified_phone:
        return "personal_self"
    if kind in ("recall", "campaign") or preset == "survey":
        return "promotional"
    return "service"


# --------------------------------------------------------------------------- #
#  Status machine (§4.1)
# --------------------------------------------------------------------------- #


class BriefStatus(StrEnum):
    DRAFT = "draft"
    SCHEDULED = "scheduled"
    DIALING = "dialing"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self in TERMINAL_BRIEF_STATUSES


TERMINAL_BRIEF_STATUSES: frozenset[BriefStatus] = frozenset(
    {BriefStatus.DONE, BriefStatus.FAILED, BriefStatus.CANCELLED}
)


class BriefEvent(StrEnum):
    SCHEDULE = "schedule"  # draft -> scheduled
    CLAIM_ALLOW = "claim_allow"  # gate allowed; attempt committed
    DEFER = "defer"  # gate deferred (hours, caps, concurrency)
    BLOCK = "block"  # gate blocked; or personal kind hit cap/pause (fail + notify)
    ANSWERED = "answered"
    NOT_ANSWERED = "not_answered"  # no_answer / busy / failed
    UNKNOWN_OUTCOME = "unknown_outcome"  # journal unresolved after sip_requested
    ENDED = "ended"  # call ended and analysed
    SERIES_COMPLETE = "series_complete"  # recurrence exhausted, no occurrence still live
    RETRY = "retry"  # outcome in only_if and attempts remain
    EXHAUSTED = "exhausted"  # MAX_ATTEMPTS / UNKNOWN_OUTCOME / MISSED
    CANCEL = "cancel"


_S = BriefStatus
_E = BriefEvent

#: ``(status, event) -> allowed next statuses``. Anything absent is illegal.
BRIEF_TRANSITIONS: dict[tuple[BriefStatus, BriefEvent], frozenset[BriefStatus]] = {
    (_S.DRAFT, _E.SCHEDULE): frozenset({_S.SCHEDULED}),
    (_S.SCHEDULED, _E.CLAIM_ALLOW): frozenset({_S.DIALING}),
    (_S.SCHEDULED, _E.DEFER): frozenset({_S.SCHEDULED}),
    (_S.SCHEDULED, _E.BLOCK): frozenset({_S.FAILED}),
    (_S.SCHEDULED, _E.EXHAUSTED): frozenset({_S.FAILED}),  # missed beyond grace (§5.3)
    # Series briefs only (``is_series``): they never dial, so nothing else can
    # finish them. The materialiser fires this once the RRULE has no further
    # occurrence (or ``expires_at`` passed) and every occurrence is terminal.
    (_S.SCHEDULED, _E.SERIES_COMPLETE): frozenset({_S.DONE}),
    # A report about the last attempt that arrives after a retry was scheduled:
    # they did pick up, or they said no. The retry must not happen.
    (_S.SCHEDULED, _E.ANSWERED): frozenset({_S.IN_PROGRESS}),
    (_S.SCHEDULED, _E.NOT_ANSWERED): frozenset({_S.FAILED}),
    (_S.DIALING, _E.ANSWERED): frozenset({_S.IN_PROGRESS}),
    (_S.DIALING, _E.RETRY): frozenset({_S.SCHEDULED}),
    (_S.DIALING, _E.EXHAUSTED): frozenset({_S.FAILED}),
    (_S.DIALING, _E.NOT_ANSWERED): frozenset({_S.SCHEDULED, _S.FAILED}),
    (_S.DIALING, _E.UNKNOWN_OUTCOME): frozenset({_S.SCHEDULED, _S.FAILED}),
    (_S.IN_PROGRESS, _E.ENDED): frozenset({_S.DONE, _S.SCHEDULED}),
    (_S.IN_PROGRESS, _E.RETRY): frozenset({_S.SCHEDULED}),
    # Cancel from any non-terminal state (§5.4 handles the live attempt).
    (_S.DRAFT, _E.CANCEL): frozenset({_S.CANCELLED}),
    (_S.SCHEDULED, _E.CANCEL): frozenset({_S.CANCELLED}),
    (_S.DIALING, _E.CANCEL): frozenset({_S.CANCELLED}),
    (_S.IN_PROGRESS, _E.CANCEL): frozenset({_S.CANCELLED}),
}


class InvalidTransition(ValueError):
    """A status change the state machine does not allow."""


def next_brief_status(
    current: BriefStatus | str, event: BriefEvent | str, target: BriefStatus | str | None = None
) -> BriefStatus:
    """Validate and return the next status.

    ``target`` picks among several allowed outcomes (e.g. ``not_answered`` may
    go back to ``scheduled`` or to ``failed``); it may be omitted when exactly
    one is allowed.
    """
    key = (BriefStatus(current), BriefEvent(event))
    allowed = BRIEF_TRANSITIONS.get(key)
    if not allowed:
        raise InvalidTransition(f"{key[1].value} is not allowed from {key[0].value}")
    if target is None:
        if len(allowed) != 1:
            raise InvalidTransition(
                f"{key[1].value} from {key[0].value} needs an explicit target: "
                f"{sorted(s.value for s in allowed)}"
            )
        return next(iter(allowed))
    chosen = BriefStatus(target)
    if chosen not in allowed:
        raise InvalidTransition(f"{key[0].value} --{key[1].value}--> {chosen.value} is not allowed")
    return chosen


def should_retry(outcome: RetryOn, policy: RetryPolicy, attempts_made: int) -> bool:
    """Retry only on real outcomes listed in ``only_if``, within ``max`` (§5.5)."""
    return outcome in policy.only_if and attempts_made <= policy.max


def default_retry_policy(kind: BriefKind) -> RetryPolicy:
    """``unknown`` is retried by default only for wake-ups and reminders (§5.3)."""
    if kind in PERSONAL_KINDS:
        # All tries fit into the 15 minutes after which such a call is missed.
        return RetryPolicy(backoff_s=[300], only_if=["no_answer", "busy", "unknown"])
    return RetryPolicy()


# --------------------------------------------------------------------------- #
#  Attempt journal states (§5.2, §5.3)
# --------------------------------------------------------------------------- #


class AttemptKind(StrEnum):
    """What an attempt dials for: a brief, or a phone verification (not a brief, §11.1)."""

    BRIEF = "brief"
    VERIFICATION = "verification"


class AttemptState(StrEnum):
    CLAIMED = "claimed"
    DISPATCHING = "dispatching"
    DISPATCHED = "dispatched"
    SIP_REQUESTED = "sip_requested"
    ANSWERED = "answered"
    ENDED = "ended"
    ABANDONED = "abandoned"
    UNKNOWN = "unknown"

    @property
    def possibly_dialed(self) -> bool:
        """From ``sip_requested`` on, the attempt is never re-dialed (§5.2 step 4)."""
        return self in _POSSIBLY_DIALED


_POSSIBLY_DIALED = frozenset(
    {AttemptState.SIP_REQUESTED, AttemptState.ANSWERED, AttemptState.ENDED, AttemptState.UNKNOWN}
)

_A = AttemptState

#: Legal journal moves. ``ended`` covers every non-answer outcome too; the
#: outcome itself is in ``call_status`` / ``sip_status_code``.
ATTEMPT_TRANSITIONS: dict[AttemptState, frozenset[AttemptState]] = {
    _A.CLAIMED: frozenset({_A.DISPATCHING, _A.ABANDONED}),
    _A.DISPATCHING: frozenset({_A.DISPATCHED, _A.ABANDONED}),
    _A.DISPATCHED: frozenset({_A.SIP_REQUESTED, _A.ABANDONED}),
    _A.SIP_REQUESTED: frozenset({_A.ANSWERED, _A.ENDED, _A.UNKNOWN}),
    _A.ANSWERED: frozenset({_A.ENDED}),
    _A.UNKNOWN: frozenset({_A.ANSWERED, _A.ENDED}),  # a late worker report still wins
    _A.ENDED: frozenset(),
    _A.ABANDONED: frozenset(),
}


def can_advance_attempt(current: AttemptState | str, target: AttemptState | str) -> bool:
    return AttemptState(target) in ATTEMPT_TRANSITIONS[AttemptState(current)]


__all__ = [
    "ATTEMPT_TRANSITIONS",
    "BRIEF_TRANSITIONS",
    "AttemptKind",
    "AttemptState",
    "BriefConstraints",
    "BriefContext",
    "BriefCreate",
    "BriefEvent",
    "BriefKind",
    "BriefResult",
    "BriefSchedule",
    "BriefStatus",
    "BriefTarget",
    "CaptureField",
    "CaptureSpec",
    "CreateTask",
    "CreatedBy",
    "E164",
    "LAUNCHED",
    "InvalidTransition",
    "NotifyOwner",
    "OnComplete",
    "PERSONAL_KINDS",
    "PersonaOverride",
    "PriceLimits",
    "Purpose",
    "RetryOn",
    "RetryPolicy",
    "ScheduleBrief",
    "SendWebhook",
    "StopCondition",
    "SuccessCriteria",
    "TERMINAL_BRIEF_STATUSES",
    "TimeWindow",
    "UpdateCrm",
    "can_advance_attempt",
    "default_retry_policy",
    "derive_purpose",
    "next_brief_status",
    "should_retry",
]
