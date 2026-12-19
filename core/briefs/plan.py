"""``CallPlan``: everything one dial attempt needs, compiled ahead of the call.

Produced by ``control_plane.briefs.compile.compile_call_plan`` (a pure
function), stored in ``calls.call_metadata.plan``, consumed by
``telephony.place_call(permit, plan, journal)`` and fetched by the worker from
``GET /internal/v1/calls/{id}/plan`` while the phone rings (§4.4, A8). LiveKit
job metadata carries only ``{call_id, call_token}``; the plan never travels
through LiveKit.

It lives in ``core`` because the worker (which may import only ``core``)
parses it. Frozen in W0-1: add optional fields only.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from core.briefs.contract import BriefKind, Purpose
from core.config.enums import Principal

PLAN_VERSION = 3


class TransferTarget(BaseModel):
    """A transfer destination the LLM may name by ``label`` only (§6.6)."""

    model_config = ConfigDict(extra="ignore")

    label: str
    #: Resolved server-side at runtime by ``can_transfer``; never shown to the LLM.
    kind: Literal["own_phone", "helpline", "agent_transfer_number", "other"]


class CallGuards(BaseModel):
    """Engine guarantees enforced in code (A12)."""

    model_config = ConfigDict(extra="forbid")

    price: dict[str, Any] | None = None
    must_not_say: list[str] = []
    confirm_actions: bool = True
    opt_out_confirmation: bool = True
    pin_required: bool = False


class CallPlan(BaseModel):
    #: The control plane deploys before the worker, so a running worker may be
    #: handed a plan with fields it does not know. It ignores them rather than
    #: dropping the call. :class:`CallGuards` still forbids extras on purpose: a
    #: worker must not run a call whose guard it cannot enforce.
    model_config = ConfigDict(extra="ignore")

    v: int = PLAN_VERSION
    call_id: str
    workspace_id: str
    user_id: str | None = None
    brief_id: str | None = None
    attempt_id: str | None = None
    kind: BriefKind | None = None
    preset: str | None = None
    purpose: Purpose
    principal: Principal = Principal.THIRD_PARTY
    timezone: str
    #: Who started the call. Added in W0-2 for calls without a brief (web,
    #: inbound); a plan without it is an outbound dial.
    direction: Literal["outbound", "inbound", "web"] = "outbound"

    #: E.164 being dialled. On inbound, the caller; empty for a web call.
    phone: str
    #: ``phone_numbers.id`` used as caller ID, and its outbound trunk.
    caller_id_number_id: str | None = None
    caller_id_e164: str | None = None
    outbound_trunk_id: str | None = None

    #: ``conversational`` (agent + LLM) or ``scripted_tts`` (verification: no
    #: LLM, no STT, no tools, NullReporter).
    mode: Literal["conversational", "scripted_tts"] = "conversational"
    #: Serialised :class:`core.config.schemas.AgentConfig`, already merged and clamped.
    agent_config: dict[str, Any] = {}
    variables: dict[str, str] = {}
    #: Disclosure first message; spoken with barge-in suppressed when not interruptible.
    first_message: str | None = None
    first_message_interruptible: bool = False
    max_duration_s: int = Field(300, ge=30, le=900)
    #: The "# This call (authoritative)" block placed before "# Non-negotiable".
    extra_context: str | None = None
    tools: list[dict[str, Any]] = []
    guards: CallGuards = CallGuards()
    transfer_targets: list[TransferTarget] = []
    #: Fernet ciphertext of the verification script; only the worker decrypts it.
    script_ciphertext: str | None = None
    #: ``{workspace_id, user_id, brief_id, attempt_id, kind, preset, purpose,
    #: principal, timezone, guards, transfer_policy}`` as listed in §4.4.
    metadata: dict[str, Any] = {}

    #: In memory only: handed from the dialer to the dial backend, which puts it
    #: in the LiveKit job metadata. Never serialised, so it reaches neither the
    #: stored plan nor the plan endpoint.
    call_token: str | None = Field(None, exclude=True, repr=False)
