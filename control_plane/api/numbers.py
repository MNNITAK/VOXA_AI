"""Phone numbers and inbound answering.

Two audiences in one router. The CRUD half is for an operator mapping a DID to
the agent that answers it. :func:`resolve_inbound_call` is for the worker, and
runs while a real caller is listening to ringback - so it does the minimum
possible work and returns an explicit rejection rather than a generic 500 when
a number is unroutable.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.schemas import (
    InboundResolveRequest,
    PhoneNumberIn,
    PhoneNumberOut,
    PhoneNumberUpdate,
)
from control_plane.db.models import DEFAULT_WORKSPACE_ID, Agent, PhoneNumber
from control_plane.db.session import get_session
from control_plane.services.inbound import InboundRejected, resolve_inbound
from control_plane.services.telephony import TelephonyError, normalise_number, telephony

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/numbers", tags=["numbers"])


@router.get("", response_model=list[PhoneNumberOut])
async def list_numbers(session: AsyncSession = Depends(get_session)) -> list[PhoneNumber]:
    rows = await session.execute(select(PhoneNumber).order_by(PhoneNumber.created_at.desc()))
    return list(rows.scalars().all())


@router.post("", response_model=PhoneNumberOut, status_code=status.HTTP_201_CREATED)
async def add_number(
    payload: PhoneNumberIn, session: AsyncSession = Depends(get_session)
) -> PhoneNumber:
    try:
        e164 = normalise_number(payload.e164)
    except TelephonyError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    existing = (
        await session.execute(select(PhoneNumber).where(PhoneNumber.e164 == e164))
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{e164} is already registered")

    if payload.agent_id and await session.get(Agent, payload.agent_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"agent {payload.agent_id} not found")

    number = PhoneNumber(
        # TEMPORARY(W0-T): routers are not scoped yet; becomes scope.workspace_id.
        workspace_id=DEFAULT_WORKSPACE_ID,
        e164=e164,
        label=payload.label,
        agent_id=payload.agent_id,
        inbound_enabled=payload.inbound_enabled,
        outbound_caller_id=payload.outbound_caller_id,
        provider=payload.provider,
        sip_trunk_id=payload.sip_trunk_id,
        monthly_cost_usd=payload.monthly_cost_usd,
    )
    session.add(number)
    await session.flush()
    logger.info("registered number %s -> agent %s", e164, payload.agent_id or "(none)")
    return number


@router.patch("/{number_id}", response_model=PhoneNumberOut)
async def update_number(
    number_id: str, payload: PhoneNumberUpdate, session: AsyncSession = Depends(get_session)
) -> PhoneNumber:
    number = await session.get(PhoneNumber, number_id)
    if number is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"number {number_id} not found")

    if payload.agent_id is not None:
        if payload.agent_id and await session.get(Agent, payload.agent_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"agent {payload.agent_id} not found")
        number.agent_id = payload.agent_id or None

    for field in ("label", "inbound_enabled", "outbound_caller_id", "is_active"):
        value = getattr(payload, field)
        if value is not None:
            setattr(number, field, value)

    return number


@router.delete("/{number_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_number(number_id: str, session: AsyncSession = Depends(get_session)) -> None:
    number = await session.get(PhoneNumber, number_id)
    if number is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"number {number_id} not found")
    await session.delete(number)


@router.post("/inbound/resolve")
async def resolve_inbound_call(
    payload: InboundResolveRequest, session: AsyncSession = Depends(get_session)
) -> dict:
    """Tell the worker who answers this call. Called once, per inbound call.

    A 409 here means "hang up" - the worker must not fall back to a default
    agent, because answering an unassigned number with someone else's agent is
    a data-leak between customers, not a graceful degradation.
    """
    try:
        return await resolve_inbound(
            session,
            dialled=payload.dialled,
            caller=payload.caller,
            room_name=payload.room_name,
            sip_call_id=payload.sip_call_id,
        )
    except InboundRejected as exc:
        logger.warning("inbound rejected for %s: %s", payload.dialled, exc)
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


@router.get("/telephony/inbound-status")
async def inbound_status() -> dict:
    """Inbound trunks and dispatch rules configured at LiveKit."""
    if not telephony.settings.livekit_configured:
        return {"configured": False, "trunks": [], "rules": [], "problem": "LiveKit not configured"}
    try:
        return {"configured": True, **await telephony.list_inbound()}
    except Exception as exc:  # noqa: BLE001
        return {"configured": False, "trunks": [], "rules": [], "problem": str(exc)}
