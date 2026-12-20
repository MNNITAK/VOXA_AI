"""Launching calls: the single, batch, CSV and retry surfaces.

Nothing here dials. :func:`launch` writes the call and its brief, which is due
now or at ``scheduled_at``; ``scheduler/dialer.py`` does the rest. How
a call ends is in ``briefs/lifecycle.py``.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs.cancel import cancel_and_hang_up
from control_plane.briefs.lifecycle import RETRYABLE_STATUSES, finalise
from control_plane.compliance import costguard
from control_plane.compliance.gate import own_phones
from control_plane.compliance.words import OTHER, why_not
from control_plane.db.models import Agent, Call, CallBrief, Contact, UserProfile, Workspace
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
    LAUNCHED,
    BriefCreate,
    BriefSchedule,
    BriefStatus,
    BriefTarget,
    RetryPolicy,
    derive_purpose,
)
from core.config.enums import CallDirection, CallStatus, FinalSource, Principal
from core.config.schemas import AgentConfig, RuntimeOverrides, merge_variables
from core.config.settings import get_settings

logger = logging.getLogger(__name__)

#: ``call_briefs.priority``: a call somebody just asked for goes before a batch.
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
    """Create a call and queue it to be dialled once the caller commits, or at
    ``scheduled_at``.

    The call is ``queued`` until the dialer takes it, usually within a second.
    What the gate or the phone network says ends up on its row.
    """
    agent = await require_scoped(session, Agent, agent_id)

    # Validate the request before the configuration: a malformed number is a
    # bad request whatever state the agent is in, and reporting the agent's
    # missing credentials instead just sends the operator down the wrong path.
    number = normalise_number(phone_number)
    if not agent.is_active and not await _is_owners(session, number):
        raise ValueError(
            f"Agent '{agent.name}' is switched off, so it can only call your own verified phone. "
            "Activate it to call others."
        )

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
    # anything up. Precedence: agent, contact, per-call, override.
    config.variables = merge_variables(
        config.variables, contact_service.prompt_variables(contact), variables
    )
    if overrides:
        config = RuntimeOverrides.model_validate(overrides).apply(config)

    call = Call(
        id=call_id,
        workspace_id=agent.workspace_id,
        agent_id=agent_id,
        campaign_id=campaign_id,
        contact_id=contact.id,
        direction=CallDirection.OUTBOUND,
        phone_number=number,
        variables=dict(config.variables),
        call_metadata={
            **await contact_service.call_timezone(session, agent.workspace_id, contact),
            **(metadata or {}),
        },
        attempt=attempt,
        scheduled_at=scheduled_at,
        status=CallStatus.SCHEDULED if scheduled_at else CallStatus.QUEUED,
    )
    session.add(call)
    await session.flush()

    # The stored plan has no token yet: the dialer mints one when it dials.
    await attach_plan(session, call, config)
    brief = await _brief_for(session, call, agent, contact, config, idempotency_key, priority)
    call.brief_id = brief.id
    call.call_metadata = {
        **call.call_metadata,
        "plan": {**call.call_metadata["plan"], "brief_id": brief.id},
    }
    await session.flush()
    return call


async def _brief_for(
    session: AsyncSession,
    call: Call,
    agent: Agent,
    contact: Contact,
    config: AgentConfig,
    idempotency_key: str | None,
    priority: int,
) -> CallBrief:
    """Every dial is an attempt of a brief (A6), so a launch gets one.

    It stands for this one call and is never retried (:data:`LAUNCHED`):
    campaigns still do their own.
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
        schedule=BriefSchedule(
            run_at=call.scheduled_at, timezone=tz, retries=RetryPolicy(max=0)
        ),
        campaign_id=call.campaign_id,
    )
    brief = CallBrief(
        workspace_id=call.workspace_id,
        created_by=LAUNCHED,
        kind=kind,
        status=BriefStatus.SCHEDULED,
        priority=priority,
        run_at=call.scheduled_at,
        next_attempt_at=call.scheduled_at or datetime.now(timezone.utc),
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


async def _is_owners(session: AsyncSession, number: str) -> bool:
    workspace = (await session.execute(select(Workspace))).scalar_one_or_none()
    phones = await own_phones(session, workspace, datetime.now(timezone.utc)) if workspace else []
    return any(phone.e164 == number for phone in phones)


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


ALL_BUSY = "Every line is busy, or calls are paused. Try again in a few minutes."


async def start_web_call(
    session: AsyncSession,
    *,
    agent_id: str,
    variables: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    signed_in_user_id: str | None = None,
) -> dict[str, Any]:
    """Provision a room and a join token. The agent is not dispatched yet.

    ``signed_in_user_id`` is who the verified session belongs to, never anything
    from the request. With their own personal assistant they are its user, so it
    gets its personal tools; every other browser call is with somebody unknown.
    """
    agent = await require_scoped(session, Agent, agent_id)
    if not agent.is_active:
        raise ValueError(f"Agent '{agent.name}' is switched off. Activate it first.")

    await _require_ready(session, agent)

    call_id = new_call_id()
    room_name = build_room_name(call_id)
    config = AgentConfig.model_validate(agent.config)
    merged_variables = merge_variables(config.variables, variables)

    admission = await costguard.admit(
        session,
        call_id=call_id,
        direction=CallDirection.WEB,
        seconds=min(config.max_call_duration_s, get_settings().max_call_seconds),
        now=datetime.now(timezone.utc),
    )
    if not admission:
        await session.commit()  # the refusal is on record
        busy = admission.reason == "CONCURRENCY"
        raise ValueError(ALL_BUSY if busy else why_not((admission.reason,)))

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
        call_metadata={
            **await contact_service.call_timezone(session, agent.workspace_id),
            **(metadata or {}),
            "channel": "web",
        },
        status=CallStatus.QUEUED,
    )
    if signed_in_user_id and await _is_own_assistant(session, agent, signed_in_user_id):
        call.principal, call.principal_user_id = Principal.USER, signed_in_user_id
    session.add(call)
    # Before LiveKit is asked: admission holds the lock every other call waits for.
    await session.commit()

    try:
        await telephony.create_web_room(call_id)
        token = await telephony.access_token(room_name, f"web-{call_id[:8]}")
    except Exception:
        logger.exception("web call %s: no room", call_id)
        await finalise(
            session, call_id, source=FinalSource.RECONCILED, status=CallStatus.FAILED,
            ended_reason="room_failed", error=OTHER,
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


async def _is_own_assistant(session: AsyncSession, agent: Agent, user_id: str) -> bool:
    found = await session.execute(
        select(UserProfile.user_id).where(
            UserProfile.workspace_id == agent.workspace_id,
            UserProfile.user_id == user_id,
            UserProfile.personal_agent_id == agent.id,
        )
    )
    return found.scalar_one_or_none() is not None


async def connect_web_call(session: AsyncSession, call_id: str) -> Call:
    """Bring the agent into a web room the browser has already joined."""
    may_connect = await costguard.may_connect(session)  # before the row, like every dial lock
    # Locked so that two clicks cannot both see a queued call.
    call = await require_scoped(session, Call, call_id, for_update=True)
    if call.direction != CallDirection.WEB:
        raise ValueError("not a browser call")
    if call.status != CallStatus.QUEUED:
        # Guards a double-click on "Talk", which would otherwise put two agents
        # in the room talking over each other.
        raise ValueError("this call has already started")

    if not may_connect:
        raise ValueError(ALL_BUSY)

    agent = await get_scoped(session, Agent, call.agent_id) if call.agent_id else None
    if agent is None:
        raise ValueError("the agent for this call no longer exists")

    config = AgentConfig.model_validate(agent.config)
    config.variables = merge_variables(config.variables, call.variables)

    granted = await costguard.granted_seconds(session, call.id)
    if granted < 30:
        raise ValueError("This call can no longer start. Start a new one.")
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
            error=OTHER,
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


OPERATOR_HANGUP = "operator_hangup"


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
    if call.brief_id:
        now = datetime.now(timezone.utc)
        await cancel_and_hang_up(session, call.brief_id, now=now, reason=OPERATOR_HANGUP)
        call = await require_scoped(session, Call, call_id, for_update=True)
        await session.refresh(call)
        if call.status == CallStatus.CANCELED:
            return call
    # No brief, or one that was over before its call.
    never_dialled = call.status in (CallStatus.QUEUED, CallStatus.SCHEDULED)
    call.status, call.ended_reason = CallStatus.CANCELED, OPERATOR_HANGUP
    if never_dialled:
        await finalise(
            session,
            call.id,
            source=FinalSource.RECONCILED,
            status=CallStatus.CANCELED,
            ended_reason=OPERATOR_HANGUP,
        )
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


__all__ = [
    "RETRYABLE_STATUSES",
    "connect_web_call",
    "finalise",
    "hang_up",
    "latest_retry",
    "launch",
    "launch_batch",
    "retry_failed",
    "start_web_call",
]
