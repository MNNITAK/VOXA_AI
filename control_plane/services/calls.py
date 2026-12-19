"""Call orchestration: create records, dispatch, record results.

The launcher surfaces (single call, batch, CSV, scheduled, retry) all funnel
through :func:`launch`, so retry semantics and cost accounting are defined once.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.compliance.gate import DialRequest, can_dial
from control_plane.compliance.permit import PermitInvalid, verify_permit
from control_plane.db.models import Agent, Call, Campaign, CampaignContact, Contact
from control_plane.services import contacts as contact_service
from control_plane.services import credentials as credential_service
from control_plane.services.plans import attach_plan, without_plan
from control_plane.services.telephony import (
    TelephonyError,
    new_call_id,
    normalise_number,
    telephony,
)
from control_plane.tenancy import require_tenant_scope
from control_plane.tenancy.queries import get_scoped, require_scoped
from core.config.enums import CallDirection, CallStatus
from core.config.schemas import AgentConfig, RuntimeOverrides, coerce_variables
from core.config.settings import get_settings

logger = logging.getLogger(__name__)

#: Statuses worth retrying. A completed or explicitly-cancelled call is not.
RETRYABLE_STATUSES = frozenset(
    {CallStatus.NO_ANSWER, CallStatus.BUSY, CallStatus.FAILED}
)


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
) -> Call:
    """Create a call record and dispatch it (or queue it, if scheduled)."""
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

    if await _legacy_gate(session, call, contact):
        await _dispatch(session, call, config)
    return call


async def _legacy_gate(session: AsyncSession, call: Call, contact: Contact) -> bool:
    """TEMPORARY(W0-3): the legacy dial path asks the compliance gate first.

    Every PSTN dial must pass ``can_dial`` (A7). Until the journalled brief
    dialer replaces ``launch()``, this adapter builds a :class:`DialRequest`
    for the legacy call, records the decision (W0-1's stub gate allows and
    audits), and checks the permit it returns before the legacy dispatch.
    The permit is not journal-consumed here: there is no attempt row yet.
    """
    now = datetime.now(timezone.utc)
    decision = await can_dial(
        session,
        DialRequest(
            call_id=call.id,
            attempt_id=None,
            phone=call.phone_number or "",
            caller_id_number_id=None,
            requested_purpose=None,
            self_demo=False,
            workspace_id=call.workspace_id,
            user_id=None,
            agent_id=call.agent_id,
            brief_id=None,
            contact_id=contact.id,
            actor="api:legacy_launch",
            is_admin_actor=False,
            recipient_tz=contact.timezone,
            disclose_ai=True,
            window=None,
            now=now,
        ),
    )
    if decision.allowed and decision.permit is not None:
        try:
            verify_permit(decision.permit, call_id=call.id, phone=call.phone_number or "")
            return True
        except PermitInvalid as exc:
            reason = f"invalid dial permit: {exc}"
    else:
        reason = ", ".join(decision.reasons) or decision.verdict

    call.status = CallStatus.FAILED
    call.error = f"blocked by the compliance gate: {reason}"
    call.ended_at = now
    logger.warning("call %s: %s", call.id, call.error)
    return False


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
    config = AgentConfig.model_validate(agent.config)
    merged_variables = coerce_variables({**config.variables, **(variables or {})})

    result = await telephony.create_web_room(call_id)
    token = await telephony.access_token(result.room_name, f"web-{call_id[:8]}")

    call = Call(
        id=call_id,
        workspace_id=agent.workspace_id,
        agent_id=agent_id,
        direction=CallDirection.WEB,
        # No phone number and no contact: nobody was dialled, and inventing a
        # contact for an anonymous browser visitor would pollute the CRM.
        phone_number=None,
        room_name=result.room_name,
        variables=merged_variables,
        call_metadata={**(metadata or {}), "channel": "web"},
        status=CallStatus.QUEUED,
    )
    session.add(call)
    await session.flush()

    logger.info("web call %s: room %s ready, awaiting browser", call_id, result.room_name)
    return {
        "call_id": call_id,
        "room_name": result.room_name,
        "token": token,
        "livekit_url": get_settings().livekit_url,
    }


async def connect_web_call(session: AsyncSession, call_id: str) -> Call:
    """Bring the agent into a web room the browser has already joined."""
    # Locked so that two clicks cannot both see a queued call.
    call = await require_scoped(session, Call, call_id, for_update=True)
    if call.direction != CallDirection.WEB:
        raise ValueError("not a browser call")
    if call.status != CallStatus.QUEUED:
        # Guards a double-click on "Talk", which would otherwise put two agents
        # in the room talking over each other.
        raise ValueError("this call has already started")

    agent = await get_scoped(session, Agent, call.agent_id) if call.agent_id else None
    if agent is None:
        raise ValueError("the agent for this call no longer exists")

    config = AgentConfig.model_validate(agent.config)
    config.variables = {**config.variables, **(call.variables or {})}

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
        call.status = CallStatus.FAILED
        call.error = str(exc)
        call.ended_at = datetime.now(timezone.utc)
        logger.error("web call %s: dispatch failed: %s", call.id, exc)
    return call


async def _dispatch(session: AsyncSession, call: Call, config: AgentConfig) -> None:
    """Hand the call to the telephony layer."""
    token = await attach_plan(session, call, config)
    # Before dialling: the worker asks for the plan while the phone rings, from
    # another connection. It also means a call that was placed is never lost to
    # a later rollback.
    await session.commit()

    try:
        result = await telephony.place_call(
            phone_number=call.phone_number or "", call_id=call.id, call_token=token
        )
    except TelephonyError as exc:
        call.status = CallStatus.FAILED
        call.error = str(exc)
        call.ended_at = datetime.now(timezone.utc)
        logger.error("call %s dispatch failed: %s", call.id, exc)
        return

    call.status = CallStatus.DIALING
    call.room_name = result.room_name
    call.started_at = datetime.now(timezone.utc)
    call.call_metadata = {
        **call.call_metadata,
        "sip_call_id": result.sip_call_id,
        "dispatch_id": result.dispatch_id,
    }


async def launch_batch(
    session: AsyncSession,
    *,
    agent_id: str,
    contacts: list[dict[str, Any]],
    concurrency: int = 3,
    metadata: dict[str, Any] | None = None,
    overrides: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Dispatch many calls, bounded by ``concurrency``.

    Bounded rather than sequential-with-sleep: a fixed delay either wastes time
    or still floods the trunk, whereas a semaphore keeps exactly N calls live.
    """
    # Once for the batch: a wrong agent is a 404, not one failure per contact.
    await require_scoped(session, Agent, agent_id)
    semaphore = asyncio.Semaphore(max(1, concurrency))
    results: list[dict[str, Any]] = []

    async def one(contact: dict[str, Any]) -> None:
        async with semaphore:
            number = contact.get("phone_number") or contact.get("phone") or ""
            try:
                call = await launch(
                    session,
                    agent_id=agent_id,
                    phone_number=number,
                    variables=contact.get("variables") or _implicit_variables(contact),
                    metadata=metadata,
                    overrides=overrides,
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

    # Dispatch is I/O-bound but shares one DB session, so run sequentially
    # against the session while letting the telephony calls overlap.
    for contact in contacts:
        await one(contact)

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


async def finalise(
    session: AsyncSession,
    call_id: str,
    *,
    status: str,
    transcript: list[dict[str, Any]] | None = None,
    events: list[dict[str, Any]] | None = None,
    metrics: dict[str, Any] | None = None,
    summary: str | None = None,
    outcome: str | None = None,
    sentiment: str | None = None,
    extracted: dict[str, Any] | None = None,
    error: str | None = None,
    recording_path: str | None = None,
    language: str | None = None,
) -> Call | None:
    """Write the durable record when a call ends."""
    call = await get_scoped(session, Call, call_id)
    if call is None:
        logger.warning("finalise: no call record for %s", call_id)
        return None

    call.status = status
    call.ended_at = datetime.now(timezone.utc)
    if transcript is not None:
        call.transcript = transcript
    if events is not None:
        # Cap stored events - a long call can generate thousands, and the
        # detail view only ever renders a window of them.
        call.events = events[-1_000:]
    if summary is not None:
        call.summary = summary
    if outcome is not None:
        call.outcome = outcome
    if sentiment is not None:
        call.sentiment = sentiment
    if extracted is not None:
        call.extracted = extracted
    if error is not None:
        call.error = error
    if recording_path is not None:
        call.recording_path = recording_path
    # The language actually spoken, which may differ from the agent's configured
    # output language when auto-detection switched mid-call.
    if language:
        call.language = language

    if metrics:
        call.metrics = metrics
        call.duration_s = float(metrics.get("duration_s", 0.0))
        call.turns = int(metrics.get("turns", 0))
        call.interruptions = int(metrics.get("interruptions", 0))
        cost = metrics.get("cost") or {}
        call.cost_total = float(cost.get("total", 0.0))
        call.cost_breakdown = cost
        call.avg_latency_ms = float((metrics.get("latency") or {}).get("avg_response_ms", 0.0))
        call.providers_used = metrics.get("providers", {}) or call.providers_used

    if call.started_at and not call.duration_s:
        call.duration_s = (call.ended_at - call.started_at).total_seconds()

    await _update_contact(session, call)
    await _advance_campaign(session, call)
    return call


async def _update_contact(session: AsyncSession, call: Call) -> None:
    """Fold the finished call into the CRM record.

    Inbound calls are linked here rather than at dispatch, because the caller's
    number is not known until the SIP participant joins.
    """
    if not call.contact_id:
        await contact_service.attach_to_call(session, call, source="inbound")
        if not call.contact_id:
            return

    # The worker merges the post-call follow-up into `extracted`; it is an
    # instruction for us, not a fact about the caller, so it is split back out
    # rather than being written to the contact as a captured field.
    captured = dict(call.extracted or {})
    follow_up = str(captured.pop("follow_up", "") or "")

    await contact_service.record_call_result(
        session,
        call,
        captures=captured,
        follow_up=follow_up,
        promote=await _capture_promotions(session, call.agent_id),
    )


async def _capture_promotions(session: AsyncSession, agent_id: str | None) -> dict[str, str]:
    """Which captured keys this agent promotes to contact attributes."""
    if not agent_id:
        return {}
    agent = await get_scoped(session, Agent, agent_id)
    if agent is None:
        return {}
    return {
        field["name"]: field["maps_to"]
        for field in (agent.config or {}).get("capture_fields") or []
        if field.get("maps_to")
    }


async def _advance_campaign(session: AsyncSession, call: Call) -> None:
    """Update the contact row and schedule a retry if warranted."""
    if not call.campaign_id:
        return

    contact = (
        await session.execute(
            select(CampaignContact).where(
                CampaignContact.campaign_id == call.campaign_id,
                CampaignContact.phone_number == call.phone_number,
            )
        )
    ).scalar_one_or_none()
    if contact is None:
        return

    contact.last_call_id = call.id
    contact.attempts += 1
    contact.status = call.status

    campaign = await get_scoped(session, Campaign, call.campaign_id)
    if campaign is None:
        return

    if call.status in RETRYABLE_STATUSES and contact.attempts < campaign.max_attempts:
        contact.status = CallStatus.QUEUED
        contact.next_attempt_at = datetime.now(timezone.utc) + timedelta(
            minutes=campaign.retry_delay_minutes
        )
        logger.info(
            "campaign %s: retrying %s at %s (attempt %d/%d)",
            campaign.id,
            contact.phone_number,
            contact.next_attempt_at.isoformat(),
            contact.attempts + 1,
            campaign.max_attempts,
        )
    else:
        campaign.completed_contacts += 1


async def retry_failed(session: AsyncSession, call_id: str) -> Call:
    """Re-dial a specific failed call as a new attempt."""
    original = await require_scoped(session, Call, call_id)
    if not original.agent_id:
        raise ValueError("original call has no agent to retry with")

    return await launch(
        session,
        agent_id=original.agent_id,
        phone_number=original.phone_number or "",
        variables=original.variables,
        metadata=without_plan(original.call_metadata),
        campaign_id=original.campaign_id,
        attempt=original.attempt + 1,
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
