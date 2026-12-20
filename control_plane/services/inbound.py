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

from control_plane.briefs.wording import answering
from control_plane.compliance import costguard
from control_plane.db.models import Agent, Call, PhoneNumber, Workspace
from control_plane.db.session import session_scope
from control_plane.services import contacts as contact_service
from control_plane.services import credentials as credential_service
from control_plane.services import open_line, routing
from control_plane.services.plans import attach_plan, compile_config, facts_for, own_zone
from control_plane.services.routing import InboundRejected, Route
from control_plane.services.telephony import TelephonyError, new_call_id, normalise_number
from control_plane.tenancy import with_scope
from control_plane.tenancy.queries import get_scoped
from core.briefs.plan import CallGuards, CallPlan
from core.config.enums import CallDirection, CallStatus, Principal, UsagePool
from core.config.schemas import AgentConfig, coerce_variables, merge_variables
from core.config.settings import get_settings
from core.utils.phone import caller_number

logger = logging.getLogger(__name__)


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
    now = datetime.now(timezone.utc)
    # The one place where the carrier's spelling becomes ours. Everything below,
    # from the caps to the contact, sees E.164 or nothing.
    known = caller_number(caller)
    row, routes = await _routes(session, dialled, known, now)
    for route in routes:
        try:
            with with_scope(route.workspace_id):
                agent, config = await _ready(session, route, row.e164)
                return await _answer(
                    session, row, route, agent, config, caller=known, raw_caller=caller, room_name=room_name,
                    sip_call_id=sip_call_id, now=now,
                )
        except InboundRejected as exc:
            if route is routes[-1]:
                raise
            logger.warning("inbound: the %s route cannot answer: %s", route.kind, exc)
    raise InboundRejected(f"{row.e164} has nobody to answer.")


async def check_inbound(session: AsyncSession, *, dialled: str, caller: str | None = None) -> Route:
    """Who would answer, as :func:`resolve_inbound` finds it. Creates nothing. Needs a system scope."""
    row, routes = await _routes(session, dialled, caller_number(caller), datetime.now(timezone.utc))
    for route in routes:
        try:
            with with_scope(route.workspace_id):
                await _ready(session, route, row.e164)
            return route
        except InboundRejected:
            if route is routes[-1]:
                raise
    raise InboundRejected(f"{row.e164} has nobody to answer.")


async def _routes(
    session: AsyncSession, dialled: str, caller: str | None, now: datetime
) -> tuple[PhoneNumber, list[Route]]:
    number = _safe_e164(dialled)
    row = await _match_number(session, number)
    if row is None:
        raise InboundRejected(
            f"{number} is not a number on this platform. Add it under Numbers "
            "and point it at an agent."
        )
    if not row.inbound_enabled:
        raise InboundRejected(f"{number} does not accept inbound calls.")
    return row, await routing.choose(session, row, caller, now)


async def _ready(session: AsyncSession, route: Route, number: str) -> tuple[Agent | None, AgentConfig]:
    """The agent of ``route``, able to answer. Needs the scope of its workspace."""
    agent = None
    if route.kind == "info":
        config = routing.info_agent()
    else:
        # An agent of another workspace reads as missing: refusing the call beats
        # letting one customer's agent answer another's line.
        agent = await get_scoped(session, Agent, route.agent_id or "")
        if agent is None or not agent.is_active:
            raise InboundRejected(f"the agent for {number} is missing or disabled.")
        config = AgentConfig.model_validate(agent.config)
        if route.kind == "personal":
            config = routing.before_pin(config)
    readiness = await credential_service.agent_readiness(session, config.model_dump(mode="json"))
    if not readiness["ready"]:
        detail = "; ".join(
            f"{modality.upper()} needs one of: {', '.join(providers)}"
            for modality, providers in readiness["missing_credentials"].items()
        )
        raise InboundRejected(f"agent '{config.name}' has no usable providers. {detail}")
    return agent, config


async def _answer(
    session: AsyncSession,
    row: PhoneNumber,
    route: Route,
    agent: Agent | None,
    config: AgentConfig,
    *,
    caller: str | None,
    raw_caller: str | None,
    room_name: str,
    sip_call_id: str | None,
    now: datetime,
) -> dict[str, Any]:
    call_id = new_call_id()
    admission = await costguard.admit(
        session,
        call_id=call_id,
        direction=CallDirection.INBOUND,
        seconds=min(config.max_call_duration_s, get_settings().max_call_seconds),
        now=now,
        caller=caller,
        per_caller=routing.UNVERIFIED_PER_DAY if route.on_platform else None,
        pool=UsagePool.SELF if route.kind == "demo" else None,
        reserve=get_settings().self_reserve if route.kind == "demo" else 0.0,
        allowance=(lambda: open_line.allowance(session, route.line, caller, now)) if route.line else None,
    )
    if not admission:
        raise InboundRejected(f"{row.e164} takes no calls right now ({admission.reason}).")
    config.max_call_duration_s = admission.seconds

    contact = None
    metadata: dict[str, Any] = {
        "route": route.kind, "dialled_number": row.e164, "sip_call_id": sip_call_id, "phone_number_id": row.id,
    }
    if route.on_platform:
        metadata["pool"] = str(UsagePool.PLATFORM)
    else:
        if route.kind == "demo":
            metadata["pool"] = str(UsagePool.SELF)
        # Only with a number we can read: everybody who withholds theirs would be one contact.
        if caller:
            contact = await contact_service.resolve(
                session, caller, workspace_id=route.workspace_id, source="inbound"
            )
        # A returning caller is greeted by name with no configuration, which is
        # the single most convincing thing a small business sees in a demo.
        config.variables = merge_variables(
            config.variables, contact_service.prompt_variables(contact) if contact else None
        )
        metadata |= await contact_service.call_timezone(session, route.workspace_id, contact)

    call = Call(
        id=call_id,
        workspace_id=route.workspace_id,
        agent_id=agent.id if agent else None,
        contact_id=contact.id if contact else None,
        direction=CallDirection.INBOUND,
        status=CallStatus.IN_PROGRESS,
        principal=Principal.USER if route.user_id else Principal.THIRD_PARTY,
        principal_user_id=route.user_id,
        phone_number=caller or (raw_caller or "").strip()[:32] or "unknown",
        room_name=room_name,
        started_at=now,
        variables=dict(config.variables),
        call_metadata=metadata,
    )
    session.add(call)
    await session.flush()

    opening = await _opening(session, config) if route.kind in ("demo", "open") else None
    token = await attach_plan(session, call, config, pin_first=route.kind == "personal", opening=opening)
    logger.info("inbound %s -> %s %s (call %s)", row.e164, route.kind, agent.id if agent else "-", call.id)
    return {
        "call_id": call.id,
        "call_token": token,
        "plan": call.call_metadata["plan"],
    }


async def _opening(session: AsyncSession, config: AgentConfig) -> str:
    """Says that an AI answers and for whom, then the agent's own greeting (§6.4)."""
    owner = (await session.execute(select(Workspace.name))).scalar_one_or_none() or config.name
    said = answering(
        config.language.output_language, name=config.name, owner=" ".join(owner.split()), recording=config.record_call
    )
    return f"{said} {config.first_message}".strip()


async def to_assistant(call: Call, *, now: datetime) -> CallPlan | None:
    """The caller of a ``demo`` call pressed ``*``: their assistant goes on with it, and
    asks for the PIN like on any call (§10). From here it is a ``personal`` call.

    It speaks with the voice of the agent before it, which cannot change during a call.
    None when there is no assistant, or their number had its unverified calls today.
    Opens its own transactions; asking again gives the same plan.
    """
    caller = caller_number(call.phone_number)
    with with_scope(call.workspace_id):
        async with session_scope() as session:
            route = await routing.assistant_of(session, caller, now)
            if route is None or route.workspace_id != call.workspace_id:
                return None
            row = await get_scoped(session, Call, call.id, for_update=True)
            if row is None or row.ended_at is not None:
                return None
            plan, metadata = _plan_of(row), dict(row.call_metadata)
            if metadata.get("switched") and plan.guards.pin_required:
                return plan
            if metadata.get("route") != "demo" or not await costguard.count_unverified(
                session, caller, limit=routing.UNVERIFIED_PER_DAY, now=now
            ):
                return None
            metadata |= {"route": "personal", "switched": True}
            metadata.pop("plan")
            row.call_metadata = metadata
            row.agent_id, row.contact_id, row.variables = route.agent_id, None, {}
            row.principal, row.principal_user_id = Principal.USER, route.user_id
            config = routing.before_pin(AgentConfig.model_validate(plan.agent_config))
            config = await compile_config(session, row, config, connectors=False)
            elapsed = int((now - (row.started_at or now)).total_seconds())
            plan.max_duration_s = min(plan.max_duration_s, elapsed + routing.UNVERIFIED_S)
            config.max_call_duration_s = max(plan.max_duration_s, 30)
            plan.agent_config = config.model_dump(mode="json")
            plan.user_id, plan.principal = route.user_id, Principal.USER
            plan.first_message, plan.extra_context, plan.variables = None, None, {}
            plan.guards, plan.metadata = CallGuards(pin_required=True), metadata
            row.call_metadata = {**metadata, "plan": plan.model_dump(mode="json")}
            return plan


async def unlock(call: Call, *, now: datetime) -> CallPlan | None:
    """The user's own assistant, for a call whose caller has just entered the PIN.

    Opens its own transactions. ``call`` only says which one it is. None when there
    is nothing to unlock: the agent is gone, or the call was not waiting for a PIN.
    Asking again gives the same plan, in case the first answer was lost.
    """
    with with_scope(call.workspace_id, user_id=call.principal_user_id):
        async with session_scope() as session:
            agent = await get_scoped(session, Agent, call.agent_id or "")
            row = await get_scoped(session, Call, call.id)
            if row is None or (row.call_metadata or {}).get("route") != "personal" or row.pin_verified_at is None:
                return None
            if not _plan_of(row).guards.pin_required:
                return _plan_of(row)
            if agent is None or not agent.is_active:
                return None
            config = AgentConfig.model_validate(agent.config)
            if row.call_metadata.get("switched"):
                config = routing.sounding_like(AgentConfig.model_validate(_plan_of(row).agent_config), config)
            await session.commit()

            admission = await costguard.verified(
                session, call_id=row.id, caller=caller_number(row.phone_number),
                seconds=min(config.max_call_duration_s, get_settings().max_call_seconds),
                started_at=row.started_at or now, now=now,
            )
            row = await get_scoped(session, Call, call.id, for_update=True)
            if row is None or row.ended_at is not None:
                await session.rollback()  # it ended meanwhile, and is settled
                return None
            plan = _plan_of(row)
            if not plan.guards.pin_required:
                await session.rollback()  # the same PIN, sent twice at once
                return plan
            config = await compile_config(session, row, config)
            plan.guards = CallGuards()
            plan.timezone = await own_zone(session, row) or plan.timezone
            # A refusal leaves the call what was booked for it.
            if admission:
                plan.max_duration_s = max(plan.max_duration_s, admission.seconds)
            config.max_call_duration_s = plan.max_duration_s
            plan.agent_config = config.model_dump(mode="json")
            plan.variables = coerce_variables(config.variables)
            plan.extra_context = await facts_for(session, agent.id)
            metadata = {**row.call_metadata, "plan": plan.model_dump(mode="json")}
            if admission:
                metadata["pool"] = str(UsagePool.SELF)
            row.call_metadata = metadata
            return plan


def _plan_of(call: Call) -> CallPlan:
    return CallPlan.model_validate(call.call_metadata["plan"])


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


__all__ = ["InboundRejected", "check_inbound", "resolve_inbound", "to_assistant", "unlock"]
