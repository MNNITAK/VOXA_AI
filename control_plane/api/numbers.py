"""Phone numbers: mapping a DID to the agent that answers it.

A workspace routes the numbers it has. Adding and removing them is an admin's
job (``/admin/numbers``): numbers are unique across the platform, so whoever
could register one freely could take over another customer's incoming calls.

The worker's side of inbound answering is ``api/internal.py``.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import AdminScope
from control_plane.api.schemas import (
    AdminPhoneNumberIn,
    AdminPhoneNumberOut,
    AdminPhoneNumberUpdate,
    PhoneNumberOut,
    PhoneNumberUpdate,
)
from control_plane.db.models import Agent, PhoneNumber, Workspace
from control_plane.db.session import get_session
from control_plane.services import selftest
from control_plane.services.selftest import SelfTest
from control_plane.services.telephony import TelephonyError, normalise_number, telephony
from control_plane.tenancy import with_scope
from control_plane.tenancy.queries import locate, require_scoped
from core.config.enums import RoutingStrategy

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/numbers", tags=["numbers"])

#: Mounted under ``/admin``, in system scope.
admin_router = APIRouter(prefix="/numbers", tags=["admin"])


@router.get("", response_model=list[PhoneNumberOut])
async def list_numbers(session: AsyncSession = Depends(get_session)) -> list[PhoneNumber]:
    rows = await session.execute(select(PhoneNumber).order_by(PhoneNumber.created_at.desc()))
    return list(rows.scalars().all())


@router.patch("/{number_id}", response_model=PhoneNumberOut)
async def update_number(
    number_id: str, payload: PhoneNumberUpdate, session: AsyncSession = Depends(get_session)
) -> PhoneNumber:
    number = await require_scoped(session, PhoneNumber, number_id)

    if payload.agent_id is not None:
        if payload.agent_id:
            await require_scoped(session, Agent, payload.agent_id)
        number.agent_id = payload.agent_id or None

    for field in ("label", "inbound_enabled", "outbound_caller_id", "is_active"):
        value = getattr(payload, field)
        if value is not None:
            setattr(number, field, value)

    return number


@router.get("/{number_id}/selftest", response_model=SelfTest)
async def test_number(number_id: str, session: AsyncSession = Depends(get_session)) -> SelfTest:
    """Would a call to this number be answered? Checks every hop it passes; calls nobody."""
    number = await require_scoped(session, PhoneNumber, number_id)
    return (await selftest.run(session, number)).for_customer()


# --------------------------------------------------------------------------- #
#  Admin: which workspace has which number
# --------------------------------------------------------------------------- #


@admin_router.get("", response_model=list[AdminPhoneNumberOut])
async def list_all_numbers(session: AsyncSession = Depends(get_session)) -> list[PhoneNumber]:
    rows = await session.execute(select(PhoneNumber).order_by(PhoneNumber.created_at.desc()))
    return list(rows.scalars().all())


@admin_router.post("", response_model=AdminPhoneNumberOut, status_code=status.HTTP_201_CREATED)
async def add_number(
    payload: AdminPhoneNumberIn, admin: AdminScope, session: AsyncSession = Depends(get_session)
) -> PhoneNumber:
    """Register a DID and give it to a workspace: the admin's own unless named."""
    try:
        e164 = normalise_number(payload.e164)
    except TelephonyError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    workspace_id = payload.workspace_id or admin.workspace_id
    if not workspace_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "workspace_id is required")
    # The local operator's workspace has no row (AUTH_PROVIDER=none).
    if payload.workspace_id and await locate(session, Workspace, workspace_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"workspace {workspace_id} not found")

    existing = (
        await session.execute(select(PhoneNumber).where(PhoneNumber.e164 == e164))
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{e164} is already registered")

    with with_scope(workspace_id):
        if payload.agent_id:
            await require_scoped(session, Agent, payload.agent_id)
        number = PhoneNumber(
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
    logger.info(
        "registered number %s in workspace %s -> agent %s",
        e164, workspace_id, payload.agent_id or "(none)",
    )
    return number


@admin_router.patch("/{number_id}", response_model=AdminPhoneNumberOut)
async def register_number(
    number_id: str,
    payload: AdminPhoneNumberUpdate,
    admin: AdminScope,
    session: AsyncSession = Depends(get_session),
) -> PhoneNumber:
    """Record a number's registration and outbound trunk, and choose how its incoming
    calls are routed. Without both of the first two the gate refuses every call from it
    to anybody but the workspace's own user."""
    number = await locate(session, PhoneNumber, number_id)
    if number is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"number {number_id} not found")
    if payload.outbound_trunk_id is not None:
        number.outbound_trunk_id = payload.outbound_trunk_id.strip() or None
    if payload.registration_ref is not None:
        number.registration_ref = payload.registration_ref.strip() or None
    if payload.registered is not None:
        number.registered_at = datetime.now(timezone.utc) if payload.registered else None
    if payload.routing_strategy is not None:
        number.routing_strategy = payload.routing_strategy
        number.is_shared = payload.routing_strategy == RoutingStrategy.BY_CALLER_ID
    if payload.unknown_caller_policy is not None:
        number.unknown_caller_policy = payload.unknown_caller_policy
    logger.info("number %s: changed by %s", number.e164, admin.user_id or admin.source)
    return number


@admin_router.get("/{number_id}/selftest", response_model=SelfTest)
async def test_any_number(number_id: str, session: AsyncSession = Depends(get_session)) -> SelfTest:
    """The same check with what to fix at LiveKit and on the server."""
    number = await locate(session, PhoneNumber, number_id)
    if number is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"number {number_id} not found")
    return await selftest.run(session, number)


@admin_router.delete(
    "/{number_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None
)
async def delete_number(number_id: str, session: AsyncSession = Depends(get_session)) -> None:
    number = await locate(session, PhoneNumber, number_id)
    if number is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"number {number_id} not found")
    await session.delete(number)


@admin_router.get("/telephony/inbound-status")
async def inbound_status() -> dict:
    """Inbound trunks and dispatch rules configured at LiveKit."""
    if not telephony.settings.livekit_configured:
        return {"configured": False, "trunks": [], "rules": [], "problem": "LiveKit not configured"}
    try:
        return {"configured": True, **await telephony.list_inbound()}
    except Exception as exc:  # noqa: BLE001
        return {"configured": False, "trunks": [], "rules": [], "problem": str(exc)}
