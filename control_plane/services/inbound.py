"""Answering an inbound call.

Outbound calls are pushed: the control plane knows everything and hands the
worker a complete payload at dispatch. Inbound calls are pulled: the carrier
rings LiveKit, LiveKit spawns a worker, and the only fact in play is which
number was dialled. So the worker asks us, and this module answers.

Everything happens while the caller is still hearing ringback, which is why the
whole lookup is one round trip and why an unroutable number is rejected here
rather than after the agent has already said hello.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.compliance import costguard
from control_plane.db.models import Agent, Call, PhoneNumber
from control_plane.services import contacts as contact_service
from control_plane.services import credentials as credential_service
from control_plane.services.plans import attach_plan
from control_plane.services.telephony import TelephonyError, new_call_id, normalise_number
from control_plane.tenancy import with_scope
from control_plane.tenancy.queries import get_scoped
from core.config.enums import CallDirection, CallStatus
from core.config.schemas import AgentConfig
from core.config.settings import get_settings

logger = logging.getLogger(__name__)


class InboundRejected(Exception):
    """No agent can answer this call. Commit all the same: why is on record."""


async def resolve_inbound(
    session: AsyncSession,
    *,
    dialled: str,
    caller: str | None,
    room_name: str,
    sip_call_id: str | None = None,
) -> dict[str, Any]:
    """Work out who answers, create the call record, return the worker payload.

    The plan is the same one ``GET /internal/v1/calls/{id}/plan`` would serve,
    returned inline because the caller is listening to ringback.

    Runs in ``system_scope``: whose number was dialled is not known until it is
    looked up. Everything after that happens inside that workspace.
    """
    number = _safe_e164(dialled)
    row = await _match_number(session, number)

    if row is None:
        raise InboundRejected(
            f"{number} is not a number on this platform. Add it under Numbers "
            "and point it at an agent."
        )
    if not row.inbound_enabled:
        raise InboundRejected(f"{number} does not accept inbound calls.")
    if not row.agent_id:
        raise InboundRejected(
            f"{number} has no agent assigned. Assign one under Numbers - "
            "answering with an arbitrary agent would be worse than not answering."
        )

    with with_scope(row.workspace_id):
        return await _answer(
            session, row, number=number, caller=caller, room_name=room_name, sip_call_id=sip_call_id
        )


async def _answer(
    session: AsyncSession,
    row: PhoneNumber,
    *,
    number: str,
    caller: str | None,
    room_name: str,
    sip_call_id: str | None,
) -> dict[str, Any]:
    # An agent of another workspace reads as missing: refusing the call beats
    # letting one customer's agent answer another's line.
    agent = await get_scoped(session, Agent, row.agent_id or "")
    if agent is None or not agent.is_active:
        raise InboundRejected(f"the agent for {number} is missing or disabled.")

    readiness = await credential_service.agent_readiness(session, agent.config or {})
    if not readiness["ready"]:
        detail = "; ".join(
            f"{modality.upper()} needs one of: {', '.join(providers)}"
            for modality, providers in readiness["missing_credentials"].items()
        )
        raise InboundRejected(f"agent '{agent.name}' has no usable providers. {detail}")

    config = AgentConfig.model_validate(agent.config)
    call_id = new_call_id()
    admission = await costguard.admit(
        session,
        call_id=call_id,
        direction=CallDirection.INBOUND,
        seconds=min(config.max_call_duration_s, get_settings().max_call_seconds),
        now=datetime.now(timezone.utc),
        caller=_safe_e164(caller) if caller else "unknown",
    )
    if not admission:
        raise InboundRejected(f"{number} takes no calls right now ({admission.reason}).")
    config.max_call_duration_s = admission.seconds

    # Inbound means the caller initiated, so the agent should let them speak
    # first rather than talking over a "hello". An agent configured for
    # outbound would otherwise open with its outbound greeting.
    caller_number = _safe_e164(caller) if caller else None

    contact = None
    if caller_number:
        contact = await contact_service.resolve(
            session,
            caller_number,
            workspace_id=row.workspace_id,
            source="inbound",
        )

    variables = dict(config.variables)
    if contact is not None:
        # A returning caller is greeted by name with no configuration, which is
        # the single most convincing thing a small business sees in a demo.
        variables.update(
            {
                key: value
                for key, value in (
                    ("name", contact.name),
                    ("email", contact.email),
                    ("company", contact.company),
                )
                if value
            }
        )
        variables.update(
            {k: v for k, v in (contact.fields or {}).items() if v not in (None, "")}
        )
    config.variables = variables

    call = Call(
        id=call_id,
        workspace_id=row.workspace_id,
        agent_id=agent.id,
        contact_id=contact.id if contact else None,
        direction=CallDirection.INBOUND,
        status=CallStatus.IN_PROGRESS,
        phone_number=caller_number or caller or "unknown",
        room_name=room_name,
        started_at=datetime.now(timezone.utc),
        variables=variables,
        call_metadata={
            "dialled_number": number,
            "sip_call_id": sip_call_id,
            "phone_number_id": row.id,
        },
    )
    session.add(call)
    await session.flush()

    token = await attach_plan(session, call, config)

    logger.info(
        "inbound %s -> agent %s (call %s, contact %s)",
        number,
        agent.name,
        call.id,
        contact.id if contact else "-",
    )

    return {
        "call_id": call.id,
        "call_token": token,
        "plan": call.call_metadata["plan"],
    }


async def _match_number(session: AsyncSession, dialled: str) -> PhoneNumber | None:
    """Find the registered DID for a dialled number, tolerating carrier formats.

    Carriers are not consistent about how they present the called number.
    Vobiz, Twilio and Telnyx variously send ``+918071582859``,
    ``918071582859``, ``08071582859`` or a bare national number, sometimes with
    a ``sip:`` user part already stripped and sometimes not. An exact string
    match rejects the call as unroutable and the caller hears silence - which
    is indistinguishable from the number not being configured at all.

    Matching is progressively looser but never ambiguous: the last-resort
    comparison is on the final 10 digits, and it only wins if exactly one
    registered number matches.
    """
    digits = re.sub(r"\D", "", dialled or "")

    candidates = [c for c in (dialled, f"+{digits}" if digits else "", digits) if c]
    for candidate in candidates:
        row = (
            await session.execute(
                select(PhoneNumber).where(
                    PhoneNumber.e164 == candidate, PhoneNumber.is_active
                )
            )
        ).scalar_one_or_none()
        if row is not None:
            if candidate != dialled:
                logger.info("inbound: matched %r to registered %s", dialled, row.e164)
            return row

    # Last resort: the national significant number. Ambiguous matches are
    # refused rather than guessed - answering the wrong customer's line is
    # worse than not answering.
    if len(digits) >= 10:
        tail = digits[-10:]
        rows = (
            await session.execute(select(PhoneNumber).where(PhoneNumber.is_active))
        ).scalars().all()
        matches = [r for r in rows if re.sub(r"\D", "", r.e164).endswith(tail)]
        if len(matches) == 1:
            logger.info("inbound: matched %r to %s on trailing digits", dialled, matches[0].e164)
            return matches[0]
        if len(matches) > 1:
            logger.error(
                "inbound: %r matches %d registered numbers - refusing rather than guessing",
                dialled,
                len(matches),
            )

    return None


def _safe_e164(raw: str | None) -> str:
    """Normalise, but never throw - caller ID is frequently malformed."""
    try:
        return normalise_number(raw or "")
    except TelephonyError:
        return (raw or "").strip() or "unknown"
