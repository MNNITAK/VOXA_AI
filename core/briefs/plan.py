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

import logging
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, model_serializer

from core.briefs.contract import BriefKind, Purpose
from core.config.enums import Principal

logger = logging.getLogger(__name__)

PLAN_VERSION = 3


class TransferTarget(BaseModel):
    """A transfer destination the LLM may name by ``label`` only (§6.6)."""

    model_config = ConfigDict(extra="forbid")

    label: str
    #: Resolved server-side at runtime by ``can_transfer``; never shown to the LLM.
    kind: Literal["own_phone", "helpline", "agent_transfer_number", "other"]


class CallGuards(BaseModel):
    """Engine guarantees enforced in code (A12).

    Dumps contain only the guards that differ from their default, so adding a
    guard does not make an older worker reject the calls that do not use it. A
    worker still rejects a plan with a guard it does not know, because that
    guard was asked for. Two rules follow: a new guard's default must mean "not
    requested", and a default must never change.
    """

    model_config = ConfigDict(extra="forbid")

    price: dict[str, Any] | None = None
    must_not_say: list[str] = []
    confirm_actions: bool = True
    opt_out_confirmation: bool = True
    pin_required: bool = False
    #: The agent never asks for a card number, PIN or OTP (``core/engine/guards.py``).
    no_card_details: bool = False

    @model_serializer(mode="wrap")
    def _only_requested(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        defaults = type(self)()
        return {k: v for k, v in data.items() if getattr(self, k) != getattr(defaults, k)}


class CallPlan(BaseModel):
    #: Strict, so a misspelt field in the control plane fails where it is
    #: written. The worker parses with :meth:`from_wire` instead.
    model_config = ConfigDict(extra="forbid")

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

    @classmethod
    def from_wire(cls, data: Mapping[str, Any]) -> CallPlan:
        """Parse a plan written by a possibly newer control plane.

        For the worker only. The control plane deploys first, so a running
        worker may be handed fields it does not know: they are dropped with a
        warning rather than costing the call. :class:`CallGuards` stays strict,
        because a worker must not run a call whose guard it cannot enforce.
        """
        known = _known_fields(cls, data, "plan")
        if isinstance(targets := known.get("transfer_targets"), list):
            known["transfer_targets"] = [
                _known_fields(TransferTarget, t, "transfer target") if isinstance(t, Mapping) else t
                for t in targets
            ]
        return cls.model_validate(known)


def _known_fields(model: type[BaseModel], data: Mapping[str, Any], what: str) -> dict[str, Any]:
    if unknown := sorted(data.keys() - model.model_fields.keys()):
        logger.warning("ignoring unknown %s fields: %s", what, ", ".join(unknown))
    return {k: v for k, v in data.items() if k in model.model_fields}
