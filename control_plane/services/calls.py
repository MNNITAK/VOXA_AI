"""Launching calls: the single, batch, CSV and retry surfaces.

Nothing here dials. :func:`launch` writes the call, its brief and a
``call.dial`` job in one transaction; ``scheduler/dialer.py`` does the rest. How
a call ends is in ``briefs/lifecycle.py``.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import completion
from control_plane.briefs.lifecycle import RETRYABLE_STATUSES, finalise
from control_plane.compliance import costguard
from control_plane.db.models import Agent, Call, CallBrief, Contact, Workspace
from control_plane.jobs import enqueue
from control_plane.services import contacts as contact_service
from control_plane.services import credentials as credential_service
from control_plane.services.plans import attach_plan, without_plan
from control_plane.services.telephony import (
    TelephonyError,
    build_room_name,
    new_call_id,
    normalise_number,
    telephony,
)
from control_plane.tenancy import require_tenant_scope
from control_plane.tenancy.queries import get_scoped, require_scoped
from core.briefs.contract import (
    BriefCreate,
    BriefSchedule,
    BriefStatus,
    BriefTarget,
    RetryPolicy,
    derive_purpose,
)
from core.config.enums import CallDirection, CallStatus, FinalSource
from core.config.schemas import AgentConfig, RuntimeOverrides, coerce_variables
from core.config.settings import get_settings

logger = logging.getLogger(__name__)

#: ``scheduler.dialer.DIAL_JOB``, which this layer may not import.
DIAL_JOB = "call.dial"
#: Job priorities: a call somebody just asked for goes before a batch.
PRIORITY_SINGLE, PRIORITY_BULK = 50, 100


async def launch(
    session: AsyncSession,
    *,
    agent_id: str,
    phone_number: str,
    variables: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    overrides: dict[str, Any] | None = None,
    campaign_id: str | None = None,
    scheduled_at: datetime | None = None,
    attempt: int = 1,
    priority: int = PRIORITY_SINGLE,
    idempotency_key: str | None = None,
) -> Call:
    """Create a call and queue it to be dialled once the caller commits.

    The call is ``queued`` until the dialer takes it, usually within a second.
    What the gate or the phone network says ends up on its row.
    """
    agent = await require_scoped(session, Agent, agent_id)
    if not agent.is_active:
        raise ValueError(f"agent '{agent.name}' is disabled")

    # Validate the request before the configuration: a malformed number is a
    # bad request whatever state the agent is in, and reporting the agent's
    # missing credentials instead just sends the operator down the wrong path.
    number = normalise_number(phone_number)

    # Refuse up front rather than connecting a call that would sit in silence.
    await _require_ready(session, agent)

    call_id = new_call_id()

    # Resolve the person before dialling, so the suppression list is honoured
    # and the call has a subject even if it never connects.
    contact = await contact_service.resolve(
        session,
        number,
        workspace_id=agent.workspace_id,
        source=f"campaign:{campaign_id}" if campaign_id else "manual",
    )
    if contact.do_not_call:
        raise ValueError(
            f"{number} is on the do-not-call list for this workspace. "
            "Remove the flag on the contact to dial them again."
        )

    # Validate the merged config now rather than discovering a bad override
    # after the callee has already picked up.
    config = AgentConfig.model_validate(agent.config)
    # A contact's known details are available to the prompt as {{name}} etc.,
    # so a returning caller is greeted by name without the operator wiring
    # anything up. Explicit per-call variables still win.
    # Captured fields are JSON-typed; prompt variables are strings.
    merged_variables = coerce_variables(
        {
            **config.variables,
            **_contact_variables(contact),
            **(variables or {}),
        }
    )
    if overrides:
        config = RuntimeOverrides.model_validate(overrides).apply(config)
    config.variables = merged_variables

    call = Call(
        id=call_id,
        workspace_id=agent.workspace_id,
        agent_id=agent_id,
        campaign_id=campaign_id,
        contact_id=contact.id,
        direction=CallDirection.OUTBOUND,
        phone_number=number,
        variables=merged_variables,
        call_metadata=metadata or {},
        attempt=attempt,
        scheduled_at=scheduled_at,
        status=CallStatus.SCHEDULED if scheduled_at else CallStatus.QUEUED,
    )
    session.add(call)
    await session.flush()

    if scheduled_at:
        logger.info("call %s scheduled for %s", call_id, scheduled_at.isoformat())
        return call

    # The stored plan has no token yet: the dialer mints one when it dials.
    await attach_plan(session, call, config)
    brief = await _brief_for(session, call, agent, contact, config, idempotency_key)
    call.brief_id = brief.id
    call.call_metadata = {
        **call.call_metadata,
        "plan": {**call.call_metadata["plan"], "brief_id": brief.id},
    }
    await enqueue(
        session,
        DIAL_JOB,
        {"call_id": call.id},
        key=f"dial:{call.id}",
        run_at=datetime.now(timezone.utc),
        priority=priority,
    )
    await session.flush()
    return call


async def _brief_for(
    session: AsyncSession,
    call: Call,
    agent: Agent,
    contact: Contact,
    config: AgentConfig,
    idempotency_key: str | None,
) -> CallBrief:
    """TEMPORARY(F2): every dial is an attempt of a brief (A6), so a launch gets one.

    It is born ``dialing``, so a scheduler looking for ``scheduled`` briefs never
    picks it up, and it has no retries: campaigns still do their own.
    """
    workspace = (
        await session.execute(select(Workspace).where(Workspace.id == call.workspace_id))
    ).scalar_one()
    kind = "campaign" if call.campaign_id else "scheduled_intent"
    tz = contact.timezone or workspace.timezone or get_settings().default_timezone
    spec = BriefCreate(
        kind=kind,
        target=BriefTarget(phone=call.phone_number, contact_id=contact.id, name=contact.name, timezone=tz),
        agent_id=agent.id,
        objective=(config.goal or f"Call placed with agent {agent.name}")[:2000],
        schedule=BriefSchedule(timezone=tz, retries=RetryPolicy(max=0)),
        campaign_id=call.campaign_id,
    )
    brief = CallBrief(
        workspace_id=call.workspace_id,
        created_by="api",
        kind=kind,
        status=BriefStatus.DIALING,
        requested_purpose=derive_purpose(kind, preset=None, target_is_own_verified_phone=False),
        campaign_id=call.campaign_id,
        agent_id=agent.id,
        contact_id=contact.id,
        target_phone=call.phone_number,
        target_name=contact.name,
        target_timezone=contact.timezone,
        tz=tz,
        spec=spec.model_dump(mode="json"),
        retry_max=0,
        idempotency_key=idempotency_key,
    )
    session.add(brief)
    await session.flush()
    return brief


async def _require_ready(session: AsyncSession, agent: Agent) -> None:
    """Refuse an agent whose providers have no usable credentials.

    Extracted so a browser call is held to exactly the same bar as a phone
    call. An agent that would sit in silence should fail at the button, not
    after the prospect has already said hello.
    """
    readiness = await credential_service.agent_readiness(session, agent.config or {})
    if readiness["ready"]:
        return

    if not require_tenant_scope().is_admin:
        # Which keys the platform holds is the admin's business (§2.2).
        raise ValueError(
            f"Agent '{agent.name}' is not ready: its speech or language providers are "
            "not available. Choose other providers for this agent."
        )
    detail = "; ".join(
        f"{modality.upper()} needs a credential for one of: {', '.join(providers)}"
        for modality, providers in readiness["missing_credentials"].items()
    )
    raise ValueError(
        f"Agent '{agent.name}' has no usable providers. {detail}. "
        "Add the keys on the Credentials page, or point this agent at "
        "providers you have configured."
    )


# --------------------------------------------------------------------------- #
#  Browser calls
# --------------------------------------------------------------------------- #
#
# A web call is a phone call with the telephony leg removed: same agent, same
# configuration, same readiness bar, same Call row - so it lands in history and
# the live monitor with no special-casing anywhere downstream.
#
# It is split into two steps on purpose. The agent greets the instant it joins,
# so dispatching it before the browser has finished negotiating WebRTC throws
# the greeting away and the prospect hears silence. `start_web_call` hands back
# a token, the browser connects, and only then does `connect_web_call` bring the
# agent in. On PSTN the ordering is the exact opposite, for the mirror-image
# reason - see `telephony.dispatch_agent`.


async def start_web_call(
    session: AsyncSession,
    *,
    agent_id: str,
    variables: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Provision a room and a join token. The agent is not dispatched yet."""
    agent = await require_scoped(session, Agent, agent_id)
    if not agent.is_active:
        raise ValueError(f"agent '{agent.name}' is disabled")

    await _require_ready(session, agent)

    call_id = new_call_id()
    room_name = build_room_name(call_id)
    config = AgentConfig.model_validate(agent.config)
    merged_variables = coerce_variables({**config.variables, **(variables or {})})

    admission = await costguard.admit(
        session,
        call_id=call_id,
        direction=CallDirection.WEB,
        seconds=min(config.max_call_duration_s, get_settings().max_call_seconds),
        now=datetime.now(timezone.utc),
    )
    if not admission:
        await session.commit()  # the refusal is on record
        raise ValueError(f"No browser call right now ({admission.reason}).")

    call = Call(
        id=call_id,
        workspace_id=agent.workspace_id,
        agent_id=agent_id,
        direction=CallDirection.WEB,
        # No phone number and no contact: nobody was dialled, and inventing a
        # contact for an anonymous browser visitor would pollute the CRM.
        phone_number=None,
        room_name=room_name,
        variables=merged_variables,
        call_metadata={**(metadata or {}), "channel": "web"},
        status=CallStatus.QUEUED,
    )
    session.add(call)
    # Before LiveKit is asked: admission holds the lock every other call waits for.
    await session.commit()

    try:
        await telephony.create_web_room(call_id)
        token = await telephony.access_token(room_name, f"web-{call_id[:8]}")
    except Exception as exc:
        await finalise(
            session, call_id, source=FinalSource.RECONCILED, status=CallStatus.FAILED,
            ended_reason="room_failed", error=str(exc),
        )
        await session.commit()
        raise

    logger.info("web call %s: room %s ready, awaiting browser", call_id, room_name)
    return {
        "call_id": call_id,
        "room_name": room_name,
        "token": token,
        "livekit_url": get_settings().livekit_url,
    }


async def connect_web_call(session: AsyncSession, call_id: str) -> Call:
    """Bring the agent into a web room the browser has already joined."""
    may_connect = await costguard.may_connect(
        session, workspace_id=require_tenant_scope().workspace_id, call_id=call_id
    )
    # Locked so that two clicks cannot both see a queued call.
    call = await require_scoped(session, Call, call_id, for_update=True)
    if call.direction != CallDirection.WEB:
        raise ValueError("not a browser call")
    if call.status != CallStatus.QUEUED:
        # Guards a double-click on "Talk", which would otherwise put two agents
        # in the room talking over each other.
        raise ValueError("this call has already started")

    if not may_connect:
        raise ValueError("every line is busy, or calls are paused; try again in a few minutes")

    agent = await get_scoped(session, Agent, call.agent_id) if call.agent_id else None
    if agent is None:
        raise ValueError("the agent for this call no longer exists")

    config = AgentConfig.model_validate(agent.config)
    config.variables = {**config.variables, **(call.variables or {})}

    granted = await costguard.granted_seconds(session, call.id)
    if granted < 30:
        raise ValueError("this call was never admitted; start a new one")
    config.max_call_duration_s = min(config.max_call_duration_s, granted)

    token = await attach_plan(session, call, config)
    call.status = CallStatus.IN_PROGRESS
    call.started_at = datetime.now(timezone.utc)
    call.answered_at = call.started_at
    # Before dispatch: the worker asks for the plan the moment it is assigned.
    await session.commit()

    try:
        await telephony.dispatch_agent(
            room_name=call.room_name or "", call_id=call.id, call_token=token
        )
    except TelephonyError as exc:
        logger.error("web call %s: dispatch failed: %s", call.id, exc)
        await finalise(
            session,
            call.id,
            source=FinalSource.RECONCILED,
            status=CallStatus.FAILED,
            ended_reason="dispatch_failed",
            error=str(exc),
        )
    return call


async def launch_batch(
    session: AsyncSession,
    *,
    agent_id: str,
    contacts: list[dict[str, Any]],
    metadata: dict[str, Any] | None = None,
    overrides: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Queue many calls. One bad contact does not stop the rest.

    How many ring at once is the dialer's limit, not the batch's.
    """
    # Once for the batch: a wrong agent is a 404, not one failure per contact.
    await require_scoped(session, Agent, agent_id)
    results: list[dict[str, Any]] = []
    for contact in contacts:
        number = contact.get("phone_number") or contact.get("phone") or ""
        try:
            call = await launch(
                session,
                agent_id=agent_id,
                phone_number=number,
                variables=contact.get("variables") or _implicit_variables(contact),
                metadata=metadata,
                overrides=overrides,
                priority=PRIORITY_BULK,
            )
            results.append(
                {
                    "phone_number": call.phone_number,
                    "call_id": call.id,
                    "status": call.status,
                    "error": call.error,
                }
            )
        except (ValueError, TelephonyError) as exc:
            results.append(
                {"phone_number": number, "call_id": None, "status": "failed", "error": str(exc)}
            )
    return results


def _implicit_variables(contact: dict[str, Any]) -> dict[str, Any]:
    """Treat every non-phone CSV column as a prompt variable."""
    return {
        key: value
        for key, value in contact.items()
        if key not in {"phone_number", "phone", "variables"} and value not in (None, "")
    }


def _contact_variables(contact: Contact) -> dict[str, Any]:
    """What the CRM knows about this person, as prompt variables."""
    known: dict[str, Any] = {
        key: value
        for key, value in (
            ("name", contact.name),
            ("email", contact.email),
            ("company", contact.company),
        )
        if value
    }
    known.update({k: v for k, v in (contact.fields or {}).items() if v not in (None, "")})
    return known


async def hang_up(session: AsyncSession, call_id: str) -> Call:
    """Stop a call on request, whatever it is doing. Commits.

    The cancel is stored before the room is deleted. A dialer between two steps
    sees it and stops, and a ringing one hangs up, so this also works on a call
    that has no room yet. The worker's report, or the dialer, completes the
    record; the status stays ``canceled``.
    """
    call = await require_scoped(session, Call, call_id, for_update=True)
    if call.ended_at is not None or call.final_source != FinalSource.NONE:
        raise ValueError("this call has already ended")
    never_dialled = call.status in (CallStatus.QUEUED, CallStatus.SCHEDULED)
    call.status = CallStatus.CANCELED
    if never_dialled:
        await finalise(
            session,
            call.id,
            source=FinalSource.RECONCILED,
            status=CallStatus.CANCELED,
            ended_reason="operator_hangup",
        )
    else:
        call.ended_reason = "operator_hangup"
        if call.brief_id:
            brief = await get_scoped(session, CallBrief, call.brief_id, for_update=True)
            if brief is not None and not BriefStatus(brief.status).is_terminal:
                brief.cancelled_at = datetime.now(timezone.utc)
                brief.status = BriefStatus.CANCELLED
                await completion.closed(session, brief, now=brief.cancelled_at)
    await session.commit()
    if call.direction == CallDirection.WEB or not never_dialled:
        await telephony.hangup(call.room_name or build_room_name(call.id))
    return call


async def latest_retry(session: AsyncSession, call_id: str) -> tuple[int, Call | None]:
    """How often a call was retried, and the last retry."""
    briefs = (
        await session.execute(
            select(CallBrief.id)
            .where(CallBrief.idempotency_key.like(f"retry:{call_id}:%"))
            .order_by(CallBrief.created_at.desc())
        )
    ).scalars().all()
    if not briefs:
        return 0, None
    call = (
        await session.execute(select(Call).where(Call.brief_id == briefs[0]))
    ).scalar_one_or_none()
    return len(briefs), call


async def retry_failed(
    session: AsyncSession, call_id: str, *, priority: int = PRIORITY_SINGLE
) -> Call:
    """Re-dial a specific failed call as a new attempt.

    A retry that has not ended yet is returned instead of starting another, so a
    second click does not ring the person twice.
    """
    original = await require_scoped(session, Call, call_id, for_update=True)
    if not original.agent_id:
        raise ValueError("original call has no agent to retry with")
    if original.ended_at is None:
        raise ValueError("this call has not ended yet")
    count, retry = await latest_retry(session, call_id)
    if retry is not None and retry.ended_at is None:
        return retry

    return await launch(
        session,
        agent_id=original.agent_id,
        phone_number=original.phone_number or "",
        variables=original.variables,
        metadata=without_plan(original.call_metadata),
        campaign_id=original.campaign_id,
        attempt=original.attempt + 1,
        priority=priority,
        idempotency_key=f"retry:{call_id}:{count + 1}",
    )


async def due_scheduled_calls(session: AsyncSession, limit: int = 50) -> list[Call]:
    """Scheduled calls whose time has arrived, in the current scope.

    A scheduler runs this in ``system_scope`` to see every workspace, then
    enters ``with_scope(call.workspace_id)`` for each call.
    """
    now = datetime.now(timezone.utc)
    rows = await session.execute(
        select(Call)
        .where(Call.status == CallStatus.SCHEDULED, Call.scheduled_at <= now)
        .order_by(Call.scheduled_at)
        .limit(limit)
    )
    return list(rows.scalars().all())


__all__ = [
    "RETRYABLE_STATUSES",
    "connect_web_call",
    "due_scheduled_calls",
    "finalise",
    "hang_up",
    "latest_retry",
    "launch",
    "launch_batch",
    "retry_failed",
    "start_web_call",
]
